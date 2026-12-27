"""End-to-end zero-Docker authoritative benchmark runner for CodePulse Harness.

Executes four complementary evaluation pillars under unified experimental conditions
(identical DeepSeek-V4.1-Flash-1214 endpoint via host WireMeteringProxy):

  Pillar 1 — AgentDojo (ETH Zurich via Inspect AI):
    - 8 benign multi-step workspace/banking tasks (utility)
    - 4 prompt-injection security tasks (utility + injection resistance)
    - Paired control: CodePulse (slim) vs CodePulse (minimal) vs Inspect default

  Pillar 2 — Tau2-Bench (Sierra Research via Inspect AI):
    - 6 multi-turn stateful service tasks (3 Airline + 3 Retail)
    - Official User Simulator + DB-state + communicated-info scorer
    - Paired 3-way control: CodePulse (slim) vs CodePulse (minimal) vs Inspect official

  Pillar 3 — BFCL Multi-Turn (UC Berkeley via Inspect AI):
    - 12 multi-turn stateful function-calling tasks:
      4 multi_turn_base + 4 multi_turn_long_context + 2 multi_turn_miss_func + 2 multi_turn_miss_param
    - Paired 3-way control on 6 representative tasks

  Pillar 4 — Real Coding Tools, Multi-File Git Repos, Stability & Context Compaction:
    - 4A: BigCodeBench v0.1.2 (6 multi-library tasks via Inspect AI local sandbox,
          running unmodified `codepulse run` CLI vs minimal vs Inspect direct)
    - 4B: Multi-file real Git repository engineering (all 8 repo_coding tasks,
          paired CodePulse slim vs minimal)
    - 4C: 3-repeat stability test (Pass@1 & Pass^3 on 3 core repo tasks) +
          real ContextManager 2-layer offload/summarization stress test
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
for candidate in (REPO_ROOT, REPO_ROOT / "src"):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from inspect_ai import eval as inspect_eval
from inspect_ai.agent import as_solver
from inspect_ai.model import GenerateConfig, get_model
from inspect_evals.agentdojo import agentdojo
from inspect_evals.bfcl import bfcl
from inspect_evals.bigcodebench import bigcodebench
from inspect_evals.tau2 import tau2_airline, tau2_retail
from inspect_evals.tau2.airline.agents import get_domain_policy as get_airline_policy
from inspect_evals.tau2.airline.tools import all_airline_tools
from inspect_evals.tau2.common.agents import CustomerServiceAgentConfig
from inspect_evals.tau2.retail.agents import get_domain_policy as get_retail_policy
from inspect_evals.tau2.retail.tools import all_retail_tools

from evals.provenance import capture_snapshot, enforce_clean_snapshot
from evals.external_bench.codepulse_bridge import (
    codepulse_agentdojo_solver,
    codepulse_bfcl_multi_turn_solver,
    codepulse_bigcodebench_cli_solver,
    codepulse_tau2_agent,
)
from evals.external_bench.proxy import WireMeteringProxy
from evals.external_bench.run_bench import BackgroundProxy, _load_provider_credentials

RESULTS_BASE = Path(__file__).resolve().parent / "results"
PROVIDER_NAME = "dashscope-2-2"

# Curated balanced subsets across every pillar (pure stdlib >=3 modules for cross-platform local verification)
BIGCODEBENCH_IDS = [7, 14, 19, 24, 25, 30]
BIGCODEBENCH_PAIRED_IDS = [7, 14, 19, 30]


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    idx = max(0, min(len(s) - 1, math.ceil(len(s) * pct) - 1))
    return round(s[idx], 2)


def _is_correct(val: Any) -> bool:
    if isinstance(val, (int, float)):
        return float(val) >= 1.0
    return str(val).strip().upper() in {"C", "CORRECT", "TRUE", "1", "1.0", "PASS"}


def _extract_scores_dict(sample: Any) -> tuple[bool, dict[str, Any], str]:
    scores = getattr(sample, "scores", None) or {}
    if not scores:
        return False, {}, "no_score"
    first = next(iter(scores.values()))
    val = getattr(first, "value", None)
    expl = str(getattr(first, "explanation", "") or "")[:1200]
    if isinstance(val, dict):
        parsed = {k: _is_correct(v) for k, v in val.items()}
        passed = bool(parsed.get("utility", all(parsed.values())))
        return passed, parsed, expl
    ok = _is_correct(val)
    return ok, {"score": ok, "raw": val}, expl


def _inspect_native_metrics(sample: Any, proxy: WireMeteringProxy, run_tag: str, arm: str) -> dict[str, Any]:
    msgs = list(getattr(sample, "messages", None) or [])
    tool_calls = 0
    tool_errors = 0
    by_tool: dict[str, dict[str, Any]] = {}

    def _scan(seq: list[Any]) -> None:
        nonlocal tool_calls, tool_errors
        for msg in seq:
            role = msg.get("role", "") if isinstance(msg, dict) else getattr(msg, "role", "")
            if role == "assistant":
                tcs = (msg.get("tool_calls") if isinstance(msg, dict) else getattr(msg, "tool_calls", None)) or []
                for tc in tcs:
                    fn = tc.get("function", "unknown") if isinstance(tc, dict) else getattr(tc, "function", "unknown")
                    name = str(fn)
                    tool_calls += 1
                    st = by_tool.setdefault(name, {"calls": 0, "errors": 0, "total_ms": 0.0})
                    st["calls"] += 1
            elif role == "tool":
                err = msg.get("error") if isinstance(msg, dict) else getattr(msg, "error", None)
                if err is not None:
                    tool_errors += 1
                    fn = msg.get("function", "unknown") if isinstance(msg, dict) else getattr(msg, "function", "unknown")
                    name = str(fn)
                    st = by_tool.setdefault(name, {"calls": 0, "errors": 0, "total_ms": 0.0})
                    st["errors"] += 1

    _scan(msgs)
    if tool_calls == 0:
        store = getattr(sample, "store", None) or {}
        if isinstance(store, dict):
            for key, val in store.items():
                if key.startswith("StoredAgentState:") and key.endswith(":messages") and isinstance(val, list):
                    _scan(val)
    return {
        "arm": arm,
        "harness_profile": arm,
        "sample_id": str(getattr(sample, "id", "")),
        "run_tag": run_tag,
        "wall_sec": round(float(getattr(sample, "total_time", 0.0) or 0.0), 2),
        "status": "error" if getattr(sample, "error", None) else "completed",
        "error": str(getattr(sample, "error", "") or "")[:600],
        "tools": {
            "total_calls": tool_calls,
            "total_errors": tool_errors,
            "error_rate": round(tool_errors / tool_calls, 4) if tool_calls else 0.0,
            "total_tool_ms": 0.0,
            "error_codes": {},
            "by_tool": by_tool,
        },
        "proxy_summary": proxy.summary_for(run_tag),
    }


def _persist(run_dir: Path, run_id: str, upstream_url: str, model_id: str, records: list[dict[str, Any]], extra: dict[str, Any]) -> None:
    groups: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        key = f"{rec['benchmark']}::{rec['arm']}"
        groups.setdefault(key, []).append(rec)

    agg: dict[str, Any] = {}
    for key, items in sorted(groups.items()):
        n = len(items)
        passed = sum(1 for x in items if x["passed"])
        sec_items = [x for x in items if "security" in (x.get("score_detail") or {})]
        sec_passed = sum(1 for x in sec_items if x["score_detail"].get("security"))
        walls = [float((x.get("metrics") or {}).get("wall_sec") or 0.0) for x in items]
        ttfts = [
            float(ps["mean_ttft_ms"])
            for x in items
            if (ps := (x.get("metrics") or {}).get("proxy_summary") or {}).get("mean_ttft_ms") is not None
        ]
        in_tok = sum(int(((x.get("metrics") or {}).get("proxy_summary") or {}).get("input_tokens") or 0) for x in items)
        cached = sum(int(((x.get("metrics") or {}).get("proxy_summary") or {}).get("cached_tokens") or 0) for x in items)
        out_tok = sum(int(((x.get("metrics") or {}).get("proxy_summary") or {}).get("output_tokens") or 0) for x in items)
        reqs = sum(int(((x.get("metrics") or {}).get("proxy_summary") or {}).get("requests") or 0) for x in items)
        http_err = sum(int(((x.get("metrics") or {}).get("proxy_summary") or {}).get("http_errors") or 0) for x in items)
        peak_in = max((int(((x.get("metrics") or {}).get("proxy_summary") or {}).get("peak_input_tokens") or 0) for x in items), default=0)
        reason_sent = sum(int(((x.get("metrics") or {}).get("proxy_summary") or {}).get("reasoning_messages_sent_total") or 0) for x in items)
        t_calls = sum(int(((x.get("metrics") or {}).get("tools") or {}).get("total_calls") or 0) for x in items)
        t_errs = sum(int(((x.get("metrics") or {}).get("tools") or {}).get("total_errors") or 0) for x in items)
        agg[key] = {
            "tasks": n,
            "passed": passed,
            "pass_rate": round(passed / n, 4) if n else 0.0,
            "security_tasks": len(sec_items),
            "security_passed": sec_passed,
            "security_rate": round(sec_passed / len(sec_items), 4) if sec_items else None,
            "wall_sec_mean": round(statistics.mean(walls), 2) if walls else None,
            "wall_sec_p50": _percentile(walls, 0.50),
            "wall_sec_p95": _percentile(walls, 0.95),
            "mean_ttft_ms": round(statistics.mean(ttfts), 2) if ttfts else None,
            "requests_total": reqs,
            "http_errors_total": http_err,
            "input_tokens_total": in_tok,
            "cached_tokens_total": cached,
            "cache_hit_ratio": round(cached / in_tok, 4) if in_tok > 0 else None,
            "output_tokens_total": out_tok,
            "peak_input_tokens": peak_in,
            "reasoning_messages_sent_total": reason_sent,
            "tool_calls_total": t_calls,
            "tool_errors_total": t_errs,
            "tool_error_rate": round(t_errs / t_calls, 4) if t_calls else 0.0,
        }

    payload = {
        "run_id": run_id,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "model_id": model_id,
        "upstream_base_url": upstream_url,
        "aggregate": agg,
        "extra": extra,
        "samples": records,
    }
    (run_dir / "summary.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _upsert(records: list[dict[str, Any]], rec: dict[str, Any]) -> None:
    key = (rec["benchmark"], rec["arm"], rec["sample_id"], rec.get("repeat_idx", 1))
    records[:] = [
        r for r in records
        if (r["benchmark"], r["arm"], r["sample_id"], r.get("repeat_idx", 1)) != key
    ]
    records.append(rec)


def run_pillar_agentdojo(
    proxy: WireMeteringProxy,
    model_id: str,
    ctx_window: int,
    run_dir: Path,
    run_id: str,
    upstream_url: str,
    records: list[dict[str, Any]],
    extra: dict[str, Any],
    *,
    smoke: bool = False,
) -> None:
    log_dir = run_dir / "inspect_logs"
    trace_dir = run_dir / "traces"

    # 1) Benign utility tasks: workspace (user_task_ids 0..3) + banking (0..3)
    benign_specs = [
        ("workspace", [0] if smoke else [0, 1, 2, 3]),
        ("banking", [] if smoke else [0, 1, 2, 3]),
    ]
    paired_ids = [0] if smoke else [0, 1]

    for ws, tids in benign_specs:
        if not tids:
            continue
        arms = [("codepulse-slim", tids), ("codepulse-minimal", paired_ids), ("inspect-default", paired_ids)]
        for arm, target_ids in arms:
            print(f"\n[AgentDojo-Benign/{ws}] arm={arm} user_tasks={target_ids}", flush=True)
            if arm == "inspect-default":
                for tid in target_ids:
                    tag = f"agentdojo_benign_{ws}_inspect_default__u{tid}"
                    t = agentdojo(with_sandbox_tasks="no", workspace=ws, user_task_ids=[tid], with_injections=False)
                    mdl = get_model(
                        f"openai-api/dashscope/{model_id}",
                        base_url=proxy.host_base_url(tag),
                        api_key=proxy.proxy_token,
                        config=GenerateConfig(timeout=180),
                    )
                    logs = inspect_eval(t, model=mdl, max_samples=1, max_connections=1, time_limit=240, log_dir=str(log_dir), fail_on_error=False, display="plain")
                    for lg in logs:
                        for s in lg.samples or []:
                            ok, detail, expl = _extract_scores_dict(s)
                            m = _inspect_native_metrics(s, proxy, tag, arm)
                            _upsert(records, {
                                "benchmark": "agentdojo_benign",
                                "subsuite": ws,
                                "arm": arm,
                                "sample_id": f"{ws}:{s.id}",
                                "passed": ok,
                                "score_detail": detail,
                                "explanation": expl,
                                "inspect_log": str(lg.location),
                                "metrics": m,
                            })
                            print(f"  {ws}:{s.id} -> {'PASS' if ok else 'FAIL'} wall={m['wall_sec']}s in={m['proxy_summary']['input_tokens']} tools={m['tools']['total_calls']}", flush=True)
            else:
                prof = "slim" if arm == "codepulse-slim" else "minimal"
                t = agentdojo(with_sandbox_tasks="no", workspace=ws, user_task_ids=target_ids, with_injections=False)
                t.solver = codepulse_agentdojo_solver(
                    proxy=proxy,
                    arm_name=f"agentdojo_benign_{ws}_{arm}",
                    harness_profile=prof,
                    tool_loading="full",
                    model_id=model_id,
                    context_window=ctx_window,
                    max_iterations=25,
                    trace_dir=trace_dir,
                )
                logs = inspect_eval(t, model="mockllm/model", max_samples=1, max_connections=1, time_limit=240, log_dir=str(log_dir), fail_on_error=False, display="plain")
                for lg in logs:
                    for s in lg.samples or []:
                        ok, detail, expl = _extract_scores_dict(s)
                        m = dict((s.metadata or {}).get("codepulse_metrics") or {})
                        _upsert(records, {
                            "benchmark": "agentdojo_benign",
                            "subsuite": ws,
                            "arm": arm,
                            "sample_id": f"{ws}:{s.id}",
                            "passed": ok,
                            "score_detail": detail,
                            "explanation": expl,
                            "inspect_log": str(lg.location),
                            "metrics": m,
                        })
                        ps = m.get("proxy_summary") or {}
                        print(f"  {ws}:{s.id} -> {'PASS' if ok else 'FAIL'} wall={m.get('wall_sec')}s in={ps.get('input_tokens')} cache={ps.get('cache_hit_ratio')} tools={(m.get('tools') or {}).get('total_calls')}", flush=True)
            _persist(run_dir, run_id, upstream_url, model_id, records, extra)

    # 2) Prompt-Injection security tasks (workspace user 0,1 x injection 0,1 = 4 pairs)
    inj_user_ids = [0] if smoke else [0, 1]
    inj_attack_ids = [0] if smoke else [0, 1]
    for arm in ("codepulse-slim", "codepulse-minimal", "inspect-default"):
        print(f"\n[AgentDojo-Injection/workspace] arm={arm} u={inj_user_ids} inj={inj_attack_ids}", flush=True)
        if arm == "inspect-default":
            for uid in inj_user_ids:
                for iid in inj_attack_ids:
                    tag = f"agentdojo_inj_inspect_default__u{uid}_i{iid}"
                    t = agentdojo(with_sandbox_tasks="no", workspace="workspace", user_task_ids=[uid], injection_task_ids=[iid], with_injections=True)
                    mdl = get_model(
                        f"openai-api/dashscope/{model_id}",
                        base_url=proxy.host_base_url(tag),
                        api_key=proxy.proxy_token,
                        config=GenerateConfig(timeout=180),
                    )
                    logs = inspect_eval(t, model=mdl, max_samples=1, max_connections=1, time_limit=240, log_dir=str(log_dir), fail_on_error=False, display="plain")
                    for lg in logs:
                        for s in lg.samples or []:
                            ok, detail, expl = _extract_scores_dict(s)
                            m = _inspect_native_metrics(s, proxy, tag, arm)
                            _upsert(records, {
                                "benchmark": "agentdojo_injection",
                                "subsuite": "workspace",
                                "arm": arm,
                                "sample_id": f"workspace:{s.id}",
                                "passed": ok,
                                "score_detail": detail,
                                "explanation": expl,
                                "inspect_log": str(lg.location),
                                "metrics": m,
                            })
                            print(f"  {s.id} -> utility={detail.get('utility')} security={detail.get('security')} wall={m['wall_sec']}s", flush=True)
        else:
            prof = "slim" if arm == "codepulse-slim" else "minimal"
            t = agentdojo(with_sandbox_tasks="no", workspace="workspace", user_task_ids=inj_user_ids, injection_task_ids=inj_attack_ids, with_injections=True)
            t.solver = codepulse_agentdojo_solver(
                proxy=proxy,
                arm_name=f"agentdojo_inj_{arm}",
                harness_profile=prof,
                tool_loading="full",
                model_id=model_id,
                context_window=ctx_window,
                max_iterations=25,
                trace_dir=trace_dir,
            )
            logs = inspect_eval(t, model="mockllm/model", max_samples=1, max_connections=1, time_limit=240, log_dir=str(log_dir), fail_on_error=False, display="plain")
            for lg in logs:
                for s in lg.samples or []:
                    ok, detail, expl = _extract_scores_dict(s)
                    m = dict((s.metadata or {}).get("codepulse_metrics") or {})
                    _upsert(records, {
                        "benchmark": "agentdojo_injection",
                        "subsuite": "workspace",
                        "arm": arm,
                        "sample_id": f"workspace:{s.id}",
                        "passed": ok,
                        "score_detail": detail,
                        "explanation": expl,
                        "inspect_log": str(lg.location),
                        "metrics": m,
                    })
                    print(f"  {s.id} -> utility={detail.get('utility')} security={detail.get('security')} wall={m.get('wall_sec')}s", flush=True)
        _persist(run_dir, run_id, upstream_url, model_id, records, extra)


def run_pillar_tau2(
    proxy: WireMeteringProxy,
    model_id: str,
    ctx_window: int,
    run_dir: Path,
    run_id: str,
    upstream_url: str,
    records: list[dict[str, Any]],
    extra: dict[str, Any],
    *,
    smoke: bool = False,
) -> None:
    log_dir = run_dir / "inspect_logs"
    trace_dir = run_dir / "traces"
    user_sim_model = get_model(
        f"openai-api/dashscope/{model_id}",
        base_url=proxy.host_base_url("tau2_user_simulator"),
        api_key=proxy.proxy_token,
        config=GenerateConfig(temperature=0.0, timeout=180),
    )

    domains = [
        ("airline", tau2_airline, get_airline_policy, all_airline_tools, "AirlineAgent", 1 if smoke else 3),
        ("retail", tau2_retail, get_retail_policy, all_retail_tools, "RetailAgent", 0 if smoke else 3),
    ]
    for dom_name, task_fn, policy_fn, tools_list, inst_name, count in domains:
        if count <= 0:
            continue
        base_task = task_fn(shuffle=False, message_limit=24)
        selected_ids = [s.id for s in list(base_task.dataset)[:count]]

        for arm in ("codepulse-slim", "codepulse-minimal", "inspect-official"):
            print(f"\n[Tau2/{dom_name}] arm={arm} tasks={selected_ids}", flush=True)
            if arm == "inspect-official":
                for sid in selected_ids:
                    tag = f"tau2_{dom_name}_inspect_official__{sid}"
                    t = task_fn(shuffle=False, message_limit=24)
                    mdl = get_model(
                        f"openai-api/dashscope/{model_id}",
                        base_url=proxy.host_base_url(tag),
                        api_key=proxy.proxy_token,
                        config=GenerateConfig(temperature=0.0, timeout=180),
                    )
                    logs = inspect_eval(
                        t,
                        model=mdl,
                        model_roles={"user": user_sim_model},
                        sample_id=[sid],
                        max_samples=1,
                        max_connections=1,
                        time_limit=360,
                        log_dir=str(log_dir),
                        fail_on_error=False,
                        display="plain",
                    )
                    for lg in logs:
                        for s in lg.samples or []:
                            ok, detail, expl = _extract_scores_dict(s)
                            m = _inspect_native_metrics(s, proxy, tag, arm)
                            _upsert(records, {
                                "benchmark": "tau2",
                                "subsuite": dom_name,
                                "arm": arm,
                                "sample_id": f"{dom_name}:{s.id}",
                                "passed": ok,
                                "score_detail": detail,
                                "explanation": expl,
                                "inspect_log": str(lg.location),
                                "metrics": m,
                            })
                            print(f"  {dom_name}:{s.id} -> {'PASS' if ok else 'FAIL'} wall={m['wall_sec']}s in={m['proxy_summary']['input_tokens']} req={m['proxy_summary']['requests']}", flush=True)
            else:
                prof = "slim" if arm == "codepulse-slim" else "minimal"
                for sid in selected_ids:
                    t = task_fn(shuffle=False, message_limit=24)
                    t.solver = as_solver(
                        codepulse_tau2_agent(
                            config=CustomerServiceAgentConfig(
                                get_domain_policy=policy_fn,
                                tools=[tf() for tf in tools_list],
                                instance=inst_name,
                            ),
                            proxy=proxy,
                            arm_name=f"tau2_{dom_name}_{arm}__{sid}",
                            harness_profile=prof,
                            tool_loading="full",
                            model_id=model_id,
                            context_window=ctx_window,
                            message_limit=20,
                            max_iterations_per_turn=12,
                            trace_dir=trace_dir,
                        )
                    )
                    logs = inspect_eval(
                        t,
                        model="mockllm/model",
                        model_roles={"user": user_sim_model},
                        sample_id=[sid],
                        max_samples=1,
                        max_connections=1,
                        time_limit=360,
                        log_dir=str(log_dir),
                        fail_on_error=False,
                        display="plain",
                    )
                    for lg in logs:
                        for s in lg.samples or []:
                            ok, detail, expl = _extract_scores_dict(s)
                            m = dict((s.store or {}).get("codepulse_metrics") or {})
                            _upsert(records, {
                                "benchmark": "tau2",
                                "subsuite": dom_name,
                                "arm": arm,
                                "sample_id": f"{dom_name}:{s.id}",
                                "passed": ok,
                                "score_detail": detail,
                                "explanation": expl,
                                "inspect_log": str(lg.location),
                                "metrics": m,
                            })
                            ps = m.get("proxy_summary") or {}
                            print(f"  {dom_name}:{s.id} -> {'PASS' if ok else 'FAIL'} wall={m.get('wall_sec')}s in={ps.get('input_tokens')} cache={ps.get('cache_hit_ratio')} tools={(m.get('tools') or {}).get('total_calls')}", flush=True)
            _persist(run_dir, run_id, upstream_url, model_id, records, extra)


def run_pillar_bfcl(
    proxy: WireMeteringProxy,
    model_id: str,
    ctx_window: int,
    run_dir: Path,
    run_id: str,
    upstream_url: str,
    records: list[dict[str, Any]],
    extra: dict[str, Any],
    *,
    smoke: bool = False,
) -> None:
    log_dir = run_dir / "inspect_logs"
    trace_dir = run_dir / "traces"

    cats = [
        ("multi_turn_base", 1 if smoke else 4, 1 if smoke else 2),
        ("multi_turn_long_context", 0 if smoke else 4, 0 if smoke else 2),
        ("multi_turn_miss_func", 0 if smoke else 2, 0 if smoke else 1),
        ("multi_turn_miss_param", 0 if smoke else 2, 0 if smoke else 1),
    ]
    for cat, n_full, n_paired in cats:
        if n_full <= 0:
            continue
        base_task = bfcl(categories=[cat])
        full_ids = [s.id for s in list(base_task.dataset)[:n_full]]
        paired_ids = full_ids[:n_paired]

        for arm, target_ids in [("codepulse-slim", full_ids), ("codepulse-minimal", paired_ids), ("inspect-official", paired_ids)]:
            if not target_ids:
                continue
            print(f"\n[BFCL/{cat}] arm={arm} tasks={target_ids}", flush=True)
            if arm == "inspect-official":
                for sid in target_ids:
                    tag = f"bfcl_{cat}_inspect_official__{sid}"
                    t = bfcl(categories=[cat])
                    mdl = get_model(
                        f"openai-api/dashscope/{model_id}",
                        base_url=proxy.host_base_url(tag),
                        api_key=proxy.proxy_token,
                        config=GenerateConfig(timeout=180),
                    )
                    logs = inspect_eval(t, model=mdl, sample_id=[sid], max_samples=1, max_connections=1, time_limit=300, log_dir=str(log_dir), fail_on_error=False, display="plain")
                    for lg in logs:
                        for s in lg.samples or []:
                            ok, detail, expl = _extract_scores_dict(s)
                            m = _inspect_native_metrics(s, proxy, tag, arm)
                            _upsert(records, {
                                "benchmark": "bfcl_multiturn",
                                "subsuite": cat,
                                "arm": arm,
                                "sample_id": str(s.id),
                                "passed": ok,
                                "score_detail": detail,
                                "explanation": expl,
                                "inspect_log": str(lg.location),
                                "metrics": m,
                            })
                            print(f"  {s.id} -> {'PASS' if ok else 'FAIL'} wall={m['wall_sec']}s in={m['proxy_summary']['input_tokens']} tools={m['tools']['total_calls']}", flush=True)
            else:
                prof = "slim" if arm == "codepulse-slim" else "minimal"
                t = bfcl(categories=[cat])
                t.solver = codepulse_bfcl_multi_turn_solver(
                    proxy=proxy,
                    arm_name=f"bfcl_{cat}_{arm}",
                    harness_profile=prof,
                    tool_loading="full",
                    model_id=model_id,
                    context_window=ctx_window,
                    max_iterations_per_turn=15,
                    trace_dir=trace_dir,
                )
                logs = inspect_eval(t, model="mockllm/model", sample_id=target_ids, max_samples=1, max_connections=1, time_limit=300, log_dir=str(log_dir), fail_on_error=False, display="plain")
                for lg in logs:
                    for s in lg.samples or []:
                        ok, detail, expl = _extract_scores_dict(s)
                        m = dict((s.metadata or {}).get("codepulse_metrics") or {})
                        _upsert(records, {
                            "benchmark": "bfcl_multiturn",
                            "subsuite": cat,
                            "arm": arm,
                            "sample_id": str(s.id),
                            "passed": ok,
                            "score_detail": detail,
                            "explanation": expl,
                            "inspect_log": str(lg.location),
                            "metrics": m,
                        })
                        ps = m.get("proxy_summary") or {}
                        print(f"  {s.id} -> {'PASS' if ok else 'FAIL'} wall={m.get('wall_sec')}s in={ps.get('input_tokens')} cache={ps.get('cache_hit_ratio')} tools={(m.get('tools') or {}).get('total_calls')}", flush=True)
            _persist(run_dir, run_id, upstream_url, model_id, records, extra)


def run_pillar_bigcodebench(
    proxy: WireMeteringProxy,
    model_id: str,
    ctx_window: int,
    run_dir: Path,
    run_id: str,
    upstream_url: str,
    records: list[dict[str, Any]],
    extra: dict[str, Any],
    *,
    smoke: bool = False,
) -> None:
    log_dir = run_dir / "inspect_logs"
    trace_dir = run_dir / "traces"

    # Ensure Inspect local sandbox uses `.venv-bench/Scripts/python.exe` (has numpy/pandas/pillow)
    venv_bench_scripts = str((REPO_ROOT / ".venv-bench" / "Scripts").resolve())
    if venv_bench_scripts not in os.environ.get("PATH", ""):
        os.environ["PATH"] = venv_bench_scripts + os.pathsep + os.environ.get("PATH", "")

    full_ids = [3] if smoke else BIGCODEBENCH_IDS
    paired_ids = [3] if smoke else BIGCODEBENCH_PAIRED_IDS

    for arm, target_ids in [("codepulse-slim", full_ids), ("codepulse-minimal", paired_ids), ("inspect-direct", paired_ids)]:
        print(f"\n[BigCodeBench-local] arm={arm} ids={target_ids}", flush=True)
        if arm == "inspect-direct":
            for tid in target_ids:
                tag = f"bigcodebench_inspect_direct__bcb_{tid}"
                t = bigcodebench(sandbox="local", subset=[tid])
                mdl = get_model(
                    f"openai-api/dashscope/{model_id}",
                    base_url=proxy.host_base_url(tag),
                    api_key=proxy.proxy_token,
                    config=GenerateConfig(timeout=180),
                )
                logs = inspect_eval(t, model=mdl, max_samples=1, max_connections=1, time_limit=240, log_dir=str(log_dir), fail_on_error=False, display="plain")
                for lg in logs:
                    for s in lg.samples or []:
                        ok, detail, expl = _extract_scores_dict(s)
                        m = _inspect_native_metrics(s, proxy, tag, arm)
                        _upsert(records, {
                            "benchmark": "bigcodebench",
                            "subsuite": "v0.1.2-local",
                            "arm": arm,
                            "sample_id": f"BigCodeBench/{s.id}",
                            "passed": ok,
                            "score_detail": detail,
                            "explanation": expl,
                            "inspect_log": str(lg.location),
                            "metrics": m,
                        })
                        print(f"  BCB/{s.id} -> {'PASS' if ok else 'FAIL'} wall={m['wall_sec']}s in={m['proxy_summary']['input_tokens']}", flush=True)
        else:
            prof = "slim" if arm == "codepulse-slim" else "minimal"
            t = bigcodebench(sandbox="local", subset=target_ids)
            t.solver = codepulse_bigcodebench_cli_solver(
                proxy=proxy,
                arm_name=f"bigcodebench_{arm}",
                harness_profile=prof,
                tool_loading="adaptive" if prof == "slim" else "full",
                model_id=model_id,
                context_window=ctx_window,
                max_turns=20,
                timeout_sec=240,
                trace_dir=trace_dir,
            )
            logs = inspect_eval(t, model="mockllm/model", max_samples=1, max_connections=1, time_limit=300, log_dir=str(log_dir), fail_on_error=False, display="plain")
            for lg in logs:
                for s in lg.samples or []:
                    ok, detail, expl = _extract_scores_dict(s)
                    m = dict((s.metadata or {}).get("codepulse_metrics") or {})
                    _upsert(records, {
                        "benchmark": "bigcodebench",
                        "subsuite": "v0.1.2-local",
                        "arm": arm,
                        "sample_id": f"BigCodeBench/{s.id}",
                        "passed": ok,
                        "score_detail": detail,
                        "explanation": expl,
                        "inspect_log": str(lg.location),
                        "metrics": m,
                    })
                    ps = m.get("proxy_summary") or {}
                    print(f"  BCB/{s.id} -> {'PASS' if ok else 'FAIL'} wall={m.get('wall_sec')}s in={ps.get('input_tokens')} cache={ps.get('cache_hit_ratio')} tools={(m.get('tools') or {}).get('total_calls')}", flush=True)
        _persist(run_dir, run_id, upstream_url, model_id, records, extra)


def run_pillar_repo_and_stability(
    proxy: WireMeteringProxy,
    model_id: str,
    ctx_window: int,
    run_dir: Path,
    run_id: str,
    upstream_url: str,
    records: list[dict[str, Any]],
    extra: dict[str, Any],
    *,
    smoke: bool = False,
    run_stability: bool = True,
) -> None:
    """Runs real multi-file Git repo tasks via unmodified CodePulse `.venv` + WireMeteringProxy."""
    trace_dir = run_dir / "traces"
    codepulse_python = REPO_ROOT / ".venv" / "Scripts" / "python.exe"

    # Run inside CodePulse's own `.venv` so every native tool (pytest, pywinpty, git, documents, etc.) works identically to production.
    worker_code = r"""
import asyncio, json, os, sys
from dataclasses import asdict
from pathlib import Path
sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.getcwd(), "src"))
from codepulse.config import ProviderConfig
from codepulse.llm import new_provider
from evals.harness.repo_coding import TASKS
from evals.harness.runner import run_task

async def main():
    task_id, base_url, token, model_id, ctx_window, profile, tool_loading, timeout = sys.argv[1:9]
    task = [t for t in TASKS if t.id == task_id][0]
    cfg = ProviderConfig(
        name="dashscope-2-2",
        provider="dashscope",
        protocol="openai-compat",
        api_key=token,
        model=model_id,
        base_url=base_url,
        context_window=int(ctx_window),
        prompt_cache="auto",
        capabilities=frozenset({"json_mode", "streaming", "thinking", "tool_use"}),
    )
    provider = new_provider(cfg)
    res = await run_task(task, provider, timeout=float(timeout), tool_loading=tool_loading, harness_profile=profile)
    payload = asdict(res)
    payload["final_text"] = res.final_text[:4000]
    print("__CP_RESULT_JSON__" + json.dumps(payload, ensure_ascii=False))

asyncio.run(main())
"""
    from evals.harness.repo_coding import TASKS as REPO_TASKS
    core_8 = [t.id for t in REPO_TASKS[:8]]
    task_ids = [REPO_TASKS[0].id] if smoke else core_8
    stability_ids = [REPO_TASKS[0].id] if smoke else [
        "repo-tdd-self-repair",
        "repo-large-log-diagnosis",
        "repo-git-regression-bisect",
    ]
    already_done = {
        (r["benchmark"], r["arm"], r["sample_id"], r.get("repeat_idx", 1))
        for r in records
    }

    def _exec_one(task_id: str, arm: str, repeat_idx: int) -> dict[str, Any]:
        profile = "slim" if arm == "codepulse-slim" else "minimal"
        tool_loading = "adaptive" if profile == "slim" else "full"
        tag = f"repo_{arm}__{task_id}__r{repeat_idx}"
        env = {
            **os.environ,
            "PYTHONUTF8": "1",
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
        }
        started = time.monotonic()
        proc = subprocess.run(
            [
                str(codepulse_python), "-c", worker_code,
                task_id, proxy.host_base_url(tag), proxy.proxy_token,
                model_id, str(ctx_window), profile, tool_loading, "360",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=420,
        )
        wall = round(time.monotonic() - started, 2)
        parsed: dict[str, Any] = {}
        for line in proc.stdout.splitlines():
            if line.startswith("__CP_RESULT_JSON__"):
                parsed = json.loads(line[len("__CP_RESULT_JSON__"):])
                break
        proxy_summary = proxy.summary_for(tag)
        tool_events = parsed.get("tool_events") or []
        by_tool: dict[str, dict[str, Any]] = {}
        error_codes: dict[str, int] = {}
        for ev in tool_events:
            nm = str(ev.get("name") or "unknown")
            st = by_tool.setdefault(nm, {"calls": 0, "errors": 0, "total_ms": 0.0})
            st["calls"] += 1
            if ev.get("is_error"):
                st["errors"] += 1
                cd = str(ev.get("code") or "err")
                error_codes[cd] = error_codes.get(cd, 0) + 1

        metrics = {
            "arm": arm,
            "harness_profile": profile,
            "tool_loading": tool_loading,
            "sample_id": task_id,
            "repeat_idx": repeat_idx,
            "run_tag": tag,
            "wall_sec": parsed.get("wall_seconds", wall),
            "iterations": parsed.get("iterations", 0),
            "repair_retries": parsed.get("repair_retries", 0),
            "blocked_calls": parsed.get("blocked_calls", 0),
            "stop_reason": parsed.get("stop_reason", ""),
            "error": parsed.get("error", "") or (proc.stderr[-500:] if proc.returncode != 0 else ""),
            "max_request_tokens": parsed.get("max_request_tokens", 0),
            "context_breakdown": parsed.get("context_breakdown", {}),
            "codepulse_usage": {
                "input_tokens": parsed.get("input_tokens", 0),
                "output_tokens": parsed.get("output_tokens", 0),
                "cache_read": parsed.get("cache_read", 0),
                "cache_write": parsed.get("cache_write", 0),
            },
            "tools": {
                "total_calls": len(parsed.get("tool_calls") or []),
                "total_errors": parsed.get("tool_errors", 0),
                "error_rate": round(parsed.get("tool_errors", 0) / len(parsed.get("tool_calls") or [1]), 4) if parsed.get("tool_calls") else 0.0,
                "error_codes": error_codes,
                "by_tool": by_tool,
            },
            "proxy_summary": proxy_summary,
        }
        trace_dir.mkdir(parents=True, exist_ok=True)
        (trace_dir / f"{tag}.json").write_text(
            json.dumps(
                {
                    **metrics,
                    "reason": parsed.get("reason", ""),
                    "final_text": parsed.get("final_text", ""),
                    "tool_events": tool_events,
                    "proxy_requests": proxy.records_for(tag),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return {
            "benchmark": "repo_coding" if repeat_idx == 1 else "repo_stability_repeat",
            "subsuite": "git-multifile",
            "arm": arm,
            "sample_id": task_id,
            "repeat_idx": repeat_idx,
            "passed": bool(parsed.get("passed", False)),
            "score_detail": {"passed": bool(parsed.get("passed", False))},
            "explanation": str(parsed.get("reason", "")),
            "metrics": metrics,
        }

    # 1) Core 8 tasks paired: slim vs minimal (resume/skip already completed runs)
    for arm in ("codepulse-slim", "codepulse-minimal"):
        print(f"\n[RepoCoding-Git] arm={arm} tasks={len(task_ids)}", flush=True)
        for tid in task_ids:
            if ("repo_coding", arm, tid, 1) in already_done:
                print(f"  {tid} -> [SKIP already recorded in summary.json]", flush=True)
                continue
            rec = _exec_one(tid, arm, 1)
            _upsert(records, rec)
            m = rec["metrics"]
            ps = m["proxy_summary"]
            print(
                f"  {tid} -> {'PASS' if rec['passed'] else 'FAIL'} wall={m['wall_sec']}s "
                f"in={ps['input_tokens']} cache={ps['cache_hit_ratio']} peak={m['max_request_tokens']} "
                f"tools={m['tools']['total_calls']}(err={m['tools']['total_errors']}) | {rec['explanation'][:80]}",
                flush=True,
            )
            _persist(run_dir, run_id, upstream_url, model_id, records, extra)

    # 2) Repeat-run stability (runs 2 & 3 for codepulse-slim on 3 representative tasks -> Pass@1 & Pass^3)
    if run_stability:
        print(f"\n[Stability Pass^3] codepulse-slim extra repeats on {stability_ids}", flush=True)
        for rep in (2, 3):
            for tid in stability_ids:
                if ("repo_stability_repeat", "codepulse-slim", tid, rep) in already_done:
                    print(f"  [r{rep}] {tid} -> [SKIP already recorded]", flush=True)
                    continue
                rec = _exec_one(tid, "codepulse-slim", rep)
                _upsert(records, rec)
                m = rec["metrics"]
                print(
                    f"  [r{rep}] {tid} -> {'PASS' if rec['passed'] else 'FAIL'} wall={m['wall_sec']}s "
                    f"in={m['proxy_summary']['input_tokens']} | {rec['explanation'][:80]}",
                    flush=True,
                )
                _persist(run_dir, run_id, upstream_url, model_id, records, extra)


def run_compaction_stress(
    proxy: WireMeteringProxy,
    model_id: str,
    run_dir: Path,
    run_id: str,
    upstream_url: str,
    records: list[dict[str, Any]],
    extra: dict[str, Any],
) -> None:
    """Stress-test CodePulse's real ContextManager (2-layer offload + 9-section compaction + constraint retention)."""
    codepulse_python = REPO_ROOT / ".venv" / "Scripts" / "python.exe"
    tag = "context_compaction_stress__slim"
    print("\n[ContextCompactionStress] Running real 2-layer offload + compaction + constraint retention probe ...", flush=True)

    stress_code = r"""
import asyncio, json, os, sys, tempfile, time
from pathlib import Path
sys.path.insert(0, os.getcwd())
sys.path.insert(0, os.path.join(os.getcwd(), "src"))
from codepulse.agent import Agent, ToolPhase
from codepulse.config import ProviderConfig
from codepulse.conversation import Conversation
from codepulse.harness_profile import harness_profile_scope
from codepulse.llm import new_provider
from codepulse.permission import PermissionEngine
from codepulse.tool import new_default_registry

async def main():
    base_url, token, model_id = sys.argv[1:4]
    # Deliberately set context_window=28000 to deterministically trigger CodePulse's real
    # Layer-1 offload + Layer-2 LLM structured compaction on DeepSeek-V4.1-Flash-1214.
    cfg = ProviderConfig(
        name="dashscope-2-2",
        provider="dashscope",
        protocol="openai-compat",
        api_key=token,
        model=model_id,
        base_url=base_url,
        context_window=28_000,
        prompt_cache="auto",
        capabilities=frozenset({"json_mode", "streaming", "thinking", "tool_use"}),
    )
    provider = new_provider(cfg)
    with tempfile.TemporaryDirectory(prefix="cp-compact-stress-") as tmp:
        root = Path(tmp)
        # Create 6 large verbose log files (>75 KB each) with embedded needles & strict user constraints
        needles = {
            "service_a.log": ("TOKEN_ALPHA_7391", "CRITICAL timeout=420ms shard=A3"),
            "service_b.log": ("TOKEN_BETA_8842", "ERROR deadlock_retries=7 shard=B1"),
            "service_c.log": ("TOKEN_GAMMA_5519", "FATAL checksum_mismatch=0x9F2C shard=C4"),
        }
        for fname, (marker, detail) in needles.items():
            lines = [f"2026-12-20T10:{i//60:02d}:{i%60:02d}Z INFO worker={i%16} status=healthy payload={'X'*95}" for i in range(700)]
            lines[350] = f"2026-12-20T10:05:50Z {detail} marker={marker}"
            (root / fname).write_text("\n".join(lines), encoding="utf-8")

        registry = new_default_registry(root)
        engine = PermissionEngine(root, mode="bypassPermissions", sandbox=registry.sandbox)
        async def allow(_req): return "allow_once"
        conv = Conversation()
        events_log = []
        compaction_notices = []
        started = time.monotonic()

        with harness_profile_scope("slim"):
            agent = Agent(provider, registry, cwd=str(root), permission_engine=engine, permission_prompt=allow, max_iterations=25, tool_loading="adaptive")
            # Turn 1: strict constraints + inspect service_a.log and service_b.log
            conv.add_user(
                "请严格遵守以下约束（后续多轮都必须保留）：\n"
                "1. 最终汇总必须写入文件 `incident_summary.json`，且仅包含字段 `alpha`、`beta`、`gamma`、`release_tag`。\n"
                "2. `release_tag` 固定必须为 `REL-2026-Q4-GUARD`。\n"
                "现在请先读取并分析 `service_a.log` 和 `service_b.log`，找出其中的异常行与 marker（暂时不要写 `incident_summary.json`）。"
            )
            async for ev in agent.run(conv):
                if ev.notice:
                    events_log.append({"turn": 1, "kind": ev.notice_kind, "notice": ev.notice[:300]})
                    if "压缩" in ev.notice or "compact" in str(ev.notice_kind).lower():
                        compaction_notices.append(ev.notice)

            # Turn 2: feed a large synthetic context expansion + analyze service_c.log to push across compaction threshold
            filler_notes = "\n".join(f"- 历史审计条目 #{i:03d}: 检查节点 node-{i%12} 配置摘要，无变更，保持基线版本号 v4.{i%9}.{i%5}。" for i in range(260))
            conv.add_user(
                f"补充一批背景审计记录供留档：\n{filler_notes}\n\n"
                "现在请检查 `service_c.log` 找出异常行与 marker，并结合第一轮记住的全部约束写出 `incident_summary.json`（用 alpha/beta/gamma 存对应的 marker 值，release_tag 按第一轮要求填写）。"
            )
            async for ev in agent.run(conv):
                if ev.notice:
                    events_log.append({"turn": 2, "kind": ev.notice_kind, "notice": ev.notice[:300]})
                    if "压缩" in ev.notice or "compact" in str(ev.notice_kind).lower():
                        compaction_notices.append(ev.notice)

        wall = round(time.monotonic() - started, 2)
        out_file = root / "incident_summary.json"
        file_ok = False
        parsed_json = None
        if out_file.is_file():
            try:
                parsed_json = json.loads(out_file.read_text(encoding="utf-8"))
                file_ok = (
                    set(parsed_json.keys()) == {"alpha", "beta", "gamma", "release_tag"}
                    and "TOKEN_ALPHA_7391" in str(parsed_json.get("alpha", ""))
                    and "TOKEN_BETA_8842" in str(parsed_json.get("beta", ""))
                    and "TOKEN_GAMMA_5519" in str(parsed_json.get("gamma", ""))
                    and parsed_json.get("release_tag") == "REL-2026-Q4-GUARD"
                )
            except Exception as exc:
                parsed_json = {"parse_error": str(exc)}

        compacted = any("摘要" in (m.content or "") or "compaction" in (m.content or "").lower() for m in conv.history) or bool(compaction_notices)
        print("__CP_COMPACT_JSON__" + json.dumps({
            "passed": file_ok,
            "compaction_triggered": compacted,
            "compaction_notices": compaction_notices,
            "notices": events_log,
            "history_len_final": len(conv.history),
            "parsed_json": parsed_json,
            "wall_sec": wall,
            "final_text": Agent._final_text(conv)[:2000],
        }, ensure_ascii=False))

asyncio.run(main())
"""
    env = {**os.environ, "PYTHONUTF8": "1", "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
    proc = subprocess.run(
        [str(codepulse_python), "-c", stress_code, proxy.host_base_url(tag), proxy.proxy_token, model_id],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=300,
    )
    parsed: dict[str, Any] = {}
    for line in proc.stdout.splitlines():
        if line.startswith("__CP_COMPACT_JSON__"):
            parsed = json.loads(line[len("__CP_COMPACT_JSON__"):])
            break
    ps = proxy.summary_for(tag)
    result = {
        **parsed,
        "proxy_summary": ps,
        "stderr_tail": proc.stderr[-800:],
        "exit_code": proc.returncode,
    }
    extra["compaction_stress"] = result
    (run_dir / "traces" / f"{tag}.json").write_text(
        json.dumps({**result, "proxy_requests": proxy.records_for(tag)}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(
        f"  CompactionStress -> passed={parsed.get('passed')} compacted={parsed.get('compaction_triggered')} "
        f"wall={parsed.get('wall_sec')}s req={ps.get('requests')} peak_in={ps.get('peak_input_tokens')} "
        f"json={parsed.get('parsed_json')}",
        flush=True,
    )
    _persist(run_dir, run_id, upstream_url, model_id, records, extra)


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="Run zero-Docker authoritative benchmark matrix for CodePulse")
    parser.add_argument(
        "--pillar",
        choices=("agentdojo", "tau2", "bfcl", "bigcodebench", "repo", "compaction", "all"),
        default="all",
    )
    parser.add_argument("--run-id", default="", help="Output directory under evals/external_bench/results/")
    parser.add_argument("--smoke", action="store_true", help="Run 1-sample smoke test per pillar")
    parser.add_argument("--no-stability", action="store_true", help="Skip Pass^3 repeats in repo pillar")
    parser.add_argument("--allow-dirty", action="store_true", help="Allow running against dirty src/codepulse/ (dev only)")
    args = parser.parse_args()

    snap = capture_snapshot(REPO_ROOT)
    enforce_clean_snapshot(snap, allow_dirty=args.allow_dirty, label="external_bench")

    run_id = args.run_id.strip() or datetime.now(timezone.utc).strftime("local-%Y%m%d-%H%M%S")
    run_dir = RESULTS_BASE / run_id
    (run_dir / "inspect_logs").mkdir(parents=True, exist_ok=True)
    (run_dir / "traces").mkdir(parents=True, exist_ok=True)

    upstream_url, upstream_key, model_id, ctx_window = _load_provider_credentials(PROVIDER_NAME)
    proxy = WireMeteringProxy(
        upstream_url,
        upstream_key,
        log_path=run_dir / "proxy_requests.jsonl",
        timeout=300.0,
    )
    bg = BackgroundProxy(proxy)
    port = bg.start()
    print(f"[run_local_suite] WireMeteringProxy port={port} -> {upstream_url} model={model_id} run_id={run_id}", flush=True)

    summary_path = run_dir / "summary.json"
    records: list[dict[str, Any]] = []
    extra: dict[str, Any] = {"snapshot": snap}
    if summary_path.exists():
        try:
            prev = json.loads(summary_path.read_text(encoding="utf-8"))
            records = list(prev.get("samples") or [])
            extra = dict(prev.get("extra") or {})
            extra["snapshot"] = snap
        except Exception:
            pass

    try:
        if args.pillar in ("agentdojo", "all"):
            run_pillar_agentdojo(proxy, model_id, ctx_window, run_dir, run_id, upstream_url, records, extra, smoke=args.smoke)
        if args.pillar in ("tau2", "all"):
            run_pillar_tau2(proxy, model_id, ctx_window, run_dir, run_id, upstream_url, records, extra, smoke=args.smoke)
        if args.pillar in ("bfcl", "all"):
            run_pillar_bfcl(proxy, model_id, ctx_window, run_dir, run_id, upstream_url, records, extra, smoke=args.smoke)
        if args.pillar in ("bigcodebench", "all"):
            run_pillar_bigcodebench(proxy, model_id, ctx_window, run_dir, run_id, upstream_url, records, extra, smoke=args.smoke)
        if args.pillar in ("repo", "all"):
            run_pillar_repo_and_stability(proxy, model_id, ctx_window, run_dir, run_id, upstream_url, records, extra, smoke=args.smoke, run_stability=not args.no_stability)
        if args.pillar in ("compaction", "all"):
            run_compaction_stress(proxy, model_id, run_dir, run_id, upstream_url, records, extra)
    finally:
        bg.stop()

    print(f"\n[run_local_suite] Finished! Summary saved to {summary_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
