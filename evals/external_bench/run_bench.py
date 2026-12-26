"""Unified Inspect AI runner for CodePulse external authoritative benchmarks.

Runs Terminal-Bench 2.0 (via ``inspect_harbor``) and SWE-bench Verified Mini
(via ``inspect_evals``) with:
- Unmodified CodePulse Harness executed inside official Docker sandboxes
- Host-side transparent HTTP metering proxy (API key isolated on host; DeepSeek
  reasoning_content & implicit cache layout preserved byte-for-byte)
- Paired control arms (``codepulse-slim``, ``codepulse-minimal``, ``inspect-react``)
  under identical model, sandbox, timeout, and verifier conditions
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import statistics
import sys
import threading
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
for candidate in (REPO_ROOT, REPO_ROOT / "src"):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from inspect_ai import Task, eval as inspect_eval
from inspect_ai.model import GenerateConfig, get_model
from inspect_evals.swe_bench import swe_bench_react_agent, swe_bench_verified_mini
from inspect_harbor import terminal_bench_2

from evals.external_bench.build_runtime import RUNTIME_TAR, build_src_tarball
from evals.external_bench.codepulse_solver import codepulse_container_solver
from evals.external_bench.proxy import WireMeteringProxy
from evals.external_bench.suites import (
    PROTOCOL,
    SWE_MINI_CURATED_6,
    SWE_PAIRED_2,
    TB2_CURATED_10,
    TB2_PAIRED_4,
)

RESULTS_BASE = Path(__file__).resolve().parent / "results"


class BackgroundProxy:
    """Runs WireMeteringProxy on its own dedicated asyncio event loop thread."""

    def __init__(self, proxy: WireMeteringProxy) -> None:
        self.proxy = proxy
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name="cp-wire-proxy", daemon=True)
        self._ready = threading.Event()
        self._error: BaseException | None = None

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self.proxy.start())
        except BaseException as exc:
            self._error = exc
            self._ready.set()
            return
        self._ready.set()
        self._loop.run_forever()

    def start(self) -> int:
        self._thread.start()
        self._ready.wait(timeout=15.0)
        if self._error is not None:
            raise self._error
        return self.proxy.port

    def stop(self) -> None:
        if self._loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(self.proxy.stop(), self._loop)
            try:
                fut.result(timeout=10.0)
            except Exception:
                pass
            self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=5.0)


def _load_provider_credentials(provider_name: str) -> tuple[str, str, str, int]:
    """Load upstream base_url, api_key, model, context_window from CodePulse config."""
    from codepulse.config import load_effective

    cfg = load_effective(str(REPO_ROOT))
    matched = [p for p in cfg.providers if p.name == provider_name]
    if not matched:
        available = [p.name for p in cfg.providers]
        raise SystemExit(f"Provider {provider_name!r} not found; available: {available}")
    p = matched[0]
    if not p.base_url or not p.api_key:
        raise SystemExit(f"Provider {provider_name!r} missing base_url or api_key")
    return p.base_url, p.api_key, p.model, int(p.context_window or PROTOCOL["context_window"])


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    idx = max(0, min(len(s) - 1, math.ceil(len(s) * pct) - 1))
    return round(s[idx], 2)


def _extract_score(sample: Any) -> tuple[bool, float, str]:
    scores = getattr(sample, "scores", None) or {}
    if not scores:
        return False, 0.0, "no_score"
    first = next(iter(scores.values()))
    val = getattr(first, "value", None)
    expl = str(getattr(first, "explanation", "") or "")
    if isinstance(val, (int, float)):
        num = float(val)
        return num >= 1.0, num, expl[:1500]
    s = str(val).strip().upper()
    passed = s in {"C", "CORRECT", "TRUE", "1", "1.0", "PASS"}
    return passed, (1.0 if passed else 0.0), expl[:1500]


def _extract_inspect_react_metrics(sample: Any, proxy: WireMeteringProxy, run_tag: str) -> dict[str, Any]:
    """Extract comparable metrics from Inspect AI's native react() sample log."""
    messages = getattr(sample, "messages", None) or []
    tool_calls = 0
    tool_errors = 0
    by_tool: dict[str, dict[str, Any]] = {}
    for msg in messages:
        role = getattr(msg, "role", "")
        if role == "assistant":
            for tc in getattr(msg, "tool_calls", None) or []:
                name = str(getattr(tc, "function", "unknown"))
                tool_calls += 1
                stat = by_tool.setdefault(name, {"calls": 0, "errors": 0, "total_ms": 0.0})
                stat["calls"] += 1
        elif role == "tool":
            err = getattr(msg, "error", None)
            if err is not None:
                tool_errors += 1
                name = str(getattr(msg, "function", "unknown"))
                stat = by_tool.setdefault(name, {"calls": 0, "errors": 0, "total_ms": 0.0})
                stat["errors"] += 1

    model_usage = getattr(sample, "model_usage", None) or {}
    in_tok = out_tok = cache_read = cache_write = 0
    for u in model_usage.values():
        in_tok += int(getattr(u, "input_tokens", 0) or 0)
        out_tok += int(getattr(u, "output_tokens", 0) or 0)
        cache_read += int(getattr(u, "input_tokens_cache_read", 0) or 0)
        cache_write += int(getattr(u, "input_tokens_cache_write", 0) or 0)

    proxy_summary = proxy.summary_for(run_tag)
    total_time = float(getattr(sample, "total_time", 0.0) or 0.0)
    return {
        "arm": "inspect-react",
        "harness_profile": "inspect-react",
        "tool_loading": "inspect-builtin",
        "sample_id": str(getattr(sample, "id", "")),
        "run_tag": run_tag,
        "wall_sec": round(total_time, 2),
        "status": "error" if getattr(sample, "error", None) else "completed",
        "outcome": str(getattr(sample, "limit", "") or ("error" if getattr(sample, "error", None) else "answered")),
        "error": str(getattr(sample, "error", "") or "")[:1000],
        "codepulse_usage": {
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cache_read": cache_read,
            "cache_write": cache_write,
        },
        "tools": {
            "total_calls": tool_calls,
            "total_errors": tool_errors,
            "error_rate": round(tool_errors / tool_calls, 4) if tool_calls else 0.0,
            "total_tool_ms": 0.0,
            "error_codes": {},
            "by_tool": by_tool,
        },
        "proxy_summary": proxy_summary,
    }


def _build_task(
    benchmark: str,
    task_ids: list[str],
    arm: str,
    proxy: WireMeteringProxy,
    *,
    model_id: str,
    context_window: int,
    max_turns: int,
    task_timeout_sec: int,
    trace_dir: Path,
) -> tuple[Task, Any, str]:
    """Return (Inspect Task, Inspect model arg, inspect_react_run_tag)."""
    if benchmark == "tb2":
        task = terminal_bench_2(
            dataset_task_names=task_ids,
            override_memory_mb=int(PROTOCOL["docker_memory_mb"]),
        )
        block_internet = False
    elif benchmark == "swe":
        # allow_internet=True enables bridge networking so container reaches host proxy;
        # CodePulse solver blackholes external HTTP/HTTPS via HTTP_PROXY=127.0.0.1:9 while
        # setting NO_PROXY=host.docker.internal.
        task = swe_bench_verified_mini(allow_internet=True)
        block_internet = True
    else:
        raise ValueError(f"Unknown benchmark: {benchmark}")

    if arm in {"codepulse-slim", "codepulse-minimal"}:
        profile = "slim" if arm == "codepulse-slim" else "minimal"
        tool_loading = "adaptive" if profile == "slim" else "full"
        task.solver = codepulse_container_solver(
            proxy=proxy,
            arm_name=f"{benchmark}_{arm}",
            harness_profile=profile,
            tool_loading=tool_loading,
            provider_name=str(PROTOCOL["provider_name"]),
            model_id=model_id,
            context_window=context_window,
            max_turns=max_turns,
            task_timeout_sec=task_timeout_sec,
            block_internet=block_internet,
            trace_dir=trace_dir,
        )
        return task, "mockllm/model", ""

    if arm == "inspect-react":
        # For SWE-bench, use official swe_bench_react_agent; for TB2, keep inspect_harbor's official default react solver.
        if benchmark == "swe":
            task.solver = swe_bench_react_agent(tool_timeout=180)
        # Route Inspect AI's host OpenAI-compatible client through our transparent metering proxy.
        react_tag = f"{benchmark}_inspect_react"
        model = get_model(
            f"openai-api/dashscope/{model_id}",
            base_url=proxy.host_base_url(react_tag),
            api_key=proxy.proxy_token,
            config=GenerateConfig(timeout=180),
        )
        return task, model, react_tag

    raise ValueError(f"Unknown arm: {arm}")


def _aggregate_records(records: list[dict[str, Any]]) -> dict[str, Any]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        key = f"{rec['benchmark']}::{rec['arm']}"
        groups.setdefault(key, []).append(rec)

    summary: dict[str, Any] = {}
    for key, items in sorted(groups.items()):
        n = len(items)
        passed = sum(1 for x in items if x["passed"])
        walls = [float(x["metrics"].get("wall_sec") or 0.0) for x in items]
        ttfts = [
            float(x["metrics"]["proxy_summary"]["mean_ttft_ms"])
            for x in items
            if (x["metrics"].get("proxy_summary") or {}).get("mean_ttft_ms") is not None
        ]
        total_in = sum(int((x["metrics"].get("proxy_summary") or {}).get("input_tokens") or 0) for x in items)
        total_cached = sum(int((x["metrics"].get("proxy_summary") or {}).get("cached_tokens") or 0) for x in items)
        total_out = sum(int((x["metrics"].get("proxy_summary") or {}).get("output_tokens") or 0) for x in items)
        total_reqs = sum(int((x["metrics"].get("proxy_summary") or {}).get("requests") or 0) for x in items)
        total_http_err = sum(int((x["metrics"].get("proxy_summary") or {}).get("http_errors") or 0) for x in items)
        peak_in = max((int((x["metrics"].get("proxy_summary") or {}).get("peak_input_tokens") or 0) for x in items), default=0)
        total_tools = sum(int((x["metrics"].get("tools") or {}).get("total_calls") or 0) for x in items)
        total_tool_err = sum(int((x["metrics"].get("tools") or {}).get("total_errors") or 0) for x in items)

        summary[key] = {
            "tasks": n,
            "passed": passed,
            "pass_rate": round(passed / n, 4) if n else 0.0,
            "wall_sec_mean": round(statistics.mean(walls), 2) if walls else None,
            "wall_sec_p50": _percentile(walls, 0.50),
            "wall_sec_p95": _percentile(walls, 0.95),
            "mean_ttft_ms": round(statistics.mean(ttfts), 2) if ttfts else None,
            "requests_total": total_reqs,
            "http_errors_total": total_http_err,
            "input_tokens_total": total_in,
            "cached_tokens_total": total_cached,
            "cache_hit_ratio": round(total_cached / total_in, 4) if total_in > 0 else None,
            "output_tokens_total": total_out,
            "peak_input_tokens": peak_in,
            "tool_calls_total": total_tools,
            "tool_errors_total": total_tool_err,
            "tool_error_rate": round(total_tool_err / total_tools, 4) if total_tools > 0 else 0.0,
        }
    return summary


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="Run authoritative external benchmarks for CodePulse via Inspect AI")
    parser.add_argument("--suite", choices=("tb2", "swe", "paired", "all"), default="all")
    parser.add_argument(
        "--arm",
        choices=("codepulse-slim", "codepulse-minimal", "inspect-react", "all"),
        default="codepulse-slim",
    )
    parser.add_argument("--tasks", default="", help="Optional comma-separated sample IDs override")
    parser.add_argument("--run-id", default="", help="Output directory name under evals/external_bench/results/")
    parser.add_argument("--max-turns", type=int, default=int(PROTOCOL["max_turns"]))
    parser.add_argument("--timeout", type=int, default=int(PROTOCOL["task_timeout_sec"]))
    args = parser.parse_args()

    # Always refresh lightweight src tarball; verify runtime tarball exists when running CodePulse arms
    build_src_tarball(force=True)
    if args.arm != "inspect-react" and not RUNTIME_TAR.exists():
        raise SystemExit(
            f"Missing cached Linux runtime bundle: {RUNTIME_TAR}\n"
            "Run: .venv\\Scripts\\python.exe evals\\external_bench\\build_runtime.py --smoke"
        )

    run_id = args.run_id.strip() or datetime.now(timezone.utc).strftime("run-%Y%m%d-%H%M%S")
    run_dir = RESULTS_BASE / run_id
    inspect_log_dir = run_dir / "inspect_logs"
    trace_dir = run_dir / "traces"
    run_dir.mkdir(parents=True, exist_ok=True)
    inspect_log_dir.mkdir(parents=True, exist_ok=True)
    trace_dir.mkdir(parents=True, exist_ok=True)

    upstream_url, upstream_key, model_id, ctx_window = _load_provider_credentials(str(PROTOCOL["provider_name"]))
    proxy = WireMeteringProxy(
        upstream_url,
        upstream_key,
        log_path=run_dir / "proxy_requests.jsonl",
        timeout=300.0,
    )
    bg_proxy = BackgroundProxy(proxy)
    port = bg_proxy.start()
    print(f"[run_bench] WireMeteringProxy listening on port {port} -> {upstream_url} (model={model_id})", flush=True)

    summary_path = run_dir / "summary.json"
    existing_records: list[dict[str, Any]] = []
    if summary_path.exists():
        try:
            prev = json.loads(summary_path.read_text(encoding="utf-8"))
            existing_records = list(prev.get("samples") or [])
        except Exception:
            existing_records = []

    custom_tasks = [t.strip() for t in args.tasks.split(",") if t.strip()]

    # Build execution plan: list of (benchmark, arm, sample_ids)
    plan: list[tuple[str, str, list[str]]] = []
    if custom_tasks:
        bench = "swe" if args.suite == "swe" else "tb2"
        arms = ["codepulse-slim", "codepulse-minimal", "inspect-react"] if args.arm == "all" else [args.arm]
        for arm in arms:
            plan.append((bench, arm, custom_tasks))
    elif args.suite == "tb2":
        arms = ["codepulse-slim", "codepulse-minimal", "inspect-react"] if args.arm == "all" else [args.arm]
        for arm in arms:
            plan.append(("tb2", arm, TB2_CURATED_10))
    elif args.suite == "swe":
        arms = ["codepulse-slim", "codepulse-minimal", "inspect-react"] if args.arm == "all" else [args.arm]
        for arm in arms:
            plan.append(("swe", arm, SWE_MINI_CURATED_6))
    elif args.suite == "paired":
        arms = ["codepulse-slim", "codepulse-minimal", "inspect-react"] if args.arm == "all" else [args.arm]
        for arm in arms:
            plan.append(("tb2", arm, TB2_PAIRED_4))
            plan.append(("swe", arm, SWE_PAIRED_2))
    else:  # all: full balanced combo requested by user
        plan.append(("tb2", "codepulse-slim", TB2_CURATED_10))
        plan.append(("swe", "codepulse-slim", SWE_MINI_CURATED_6))
        for ctrl_arm in ("codepulse-minimal", "inspect-react"):
            plan.append(("tb2", ctrl_arm, TB2_PAIRED_4))
            plan.append(("swe", ctrl_arm, SWE_PAIRED_2))

    try:
        for benchmark, arm, task_ids in plan:
            print(f"\n=== Running benchmark={benchmark} arm={arm} tasks={len(task_ids)} ===", flush=True)
            # For inspect-react, run one sample at a time so proxy attribution is 100% per-sample exact.
            batches = [[tid] for tid in task_ids] if arm == "inspect-react" else [task_ids]
            for batch in batches:
                task, model_arg, react_base_tag = _build_task(
                    benchmark,
                    batch,
                    arm,
                    proxy,
                    model_id=model_id,
                    context_window=ctx_window,
                    max_turns=args.max_turns,
                    task_timeout_sec=args.timeout,
                    trace_dir=trace_dir,
                )
                sample_filter = batch if benchmark == "swe" else None
                if arm == "inspect-react" and len(batch) == 1:
                    # Override model base_url with per-sample tag for exact wire telemetry attribution
                    per_sample_tag = f"{react_base_tag}__{batch[0].replace('/', '_')}"
                    model_arg = get_model(
                        f"openai-api/dashscope/{model_id}",
                        base_url=proxy.host_base_url(per_sample_tag),
                        api_key=proxy.proxy_token,
                        config=GenerateConfig(timeout=180),
                    )
                else:
                    per_sample_tag = react_base_tag

                logs = inspect_eval(
                    task,
                    model=model_arg,
                    sample_id=sample_filter,
                    max_samples=1,
                    max_connections=1,
                    message_limit=args.max_turns * 2 + 10 if arm == "inspect-react" else None,
                    time_limit=args.timeout + 120,
                    working_limit=args.timeout + 120,
                    log_dir=str(inspect_log_dir),
                    fail_on_error=False,
                    retry_on_error=0,
                    display="plain",
                )
                for log in logs:
                    eval_log_file = str(getattr(log, "location", ""))
                    for sample in getattr(log, "samples", None) or []:
                        passed, score_val, explanation = _extract_score(sample)
                        if arm == "inspect-react":
                            metrics = _extract_inspect_react_metrics(sample, proxy, per_sample_tag)
                        else:
                            metrics = dict((sample.metadata or {}).get("codepulse_metrics") or {})
                        rec = {
                            "benchmark": benchmark,
                            "arm": arm,
                            "sample_id": str(sample.id),
                            "passed": passed,
                            "score": score_val,
                            "explanation": explanation,
                            "inspect_log": eval_log_file,
                            "inspect_error": str(getattr(sample, "error", "") or "")[:1000],
                            "metrics": metrics,
                        }
                        # Replace if same (benchmark, arm, sample_id) already exists
                        existing_records = [
                            r for r in existing_records
                            if not (r["benchmark"] == benchmark and r["arm"] == arm and r["sample_id"] == rec["sample_id"])
                        ]
                        existing_records.append(rec)
                        ps = metrics.get("proxy_summary") or {}
                        ts = metrics.get("tools") or {}
                        print(
                            f"  [{benchmark}/{arm}] {rec['sample_id']} -> {'PASS' if passed else 'FAIL'} "
                            f"wall={metrics.get('wall_sec')}s req={ps.get('requests')} "
                            f"in={ps.get('input_tokens')} (cache={ps.get('cache_hit_ratio')}) "
                            f"out={ps.get('output_tokens')} tools={ts.get('total_calls')}(err={ts.get('total_errors')})",
                            flush=True,
                        )
                # Persist incrementally after every batch
                payload = {
                    "run_id": run_id,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "protocol": {
                        **PROTOCOL,
                        "max_turns": args.max_turns,
                        "task_timeout_sec": args.timeout,
                        "upstream_base_url": upstream_url,
                        "model_id": model_id,
                    },
                    "aggregate": _aggregate_records(existing_records),
                    "samples": existing_records,
                }
                summary_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        bg_proxy.stop()

    print(f"\n[run_bench] Saved summary to {summary_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
