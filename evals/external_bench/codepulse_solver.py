"""Inspect AI custom @solver bridging unmodified CodePulse CLI inside task containers.

Zero changes to ``src/codepulse/``. Inside each task's official Docker sandbox:
1. Unpacks the cached relocatable Linux Python 3.12 + pure-Python deps bundle
   into ``/opt/codepulse-runtime/`` (contains ``.venv/pyvenv.cfg`` so CodePulse's
   ``python_runtime._is_unrelated_app_venv`` preserves the container's own Python/conda).
2. Writes an ephemeral ``CODEPULSE_HOME=/tmp/cp-home/config.yaml`` pointing at the
   host transparent metering proxy (API key stays strictly on the host).
3. Executes ``python -m codepulse run --permission-mode bypassPermissions --no-mcp
   --no-session --output-format jsonl`` against the exact task prompt.
4. Collects full JSONL events, tool statistics, stderr diagnostics, and proxy
   wire-level TTFT/latency/token/cache telemetry into Inspect TaskState metadata
   and standalone per-sample trace files.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import time
from typing import Any

from inspect_ai.model import ModelOutput
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import sandbox
import yaml

from .build_runtime import RUNTIME_TAR, SRC_TAR
from .proxy import WireMeteringProxy


def _safe_tag(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_") or "sample"


def _parse_jsonl(raw: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    events: list[dict[str, Any]] = []
    done_record: dict[str, Any] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            events.append(obj)
            if obj.get("type") == "done":
                done_record = obj
    return events, done_record


def _summarize_tool_events(events: list[dict[str, Any]], done_record: dict[str, Any]) -> dict[str, Any]:
    by_name: dict[str, dict[str, Any]] = {}
    tool_starts: dict[str, dict[str, Any]] = {}
    timeline: list[dict[str, Any]] = []
    total_tool_ms = 0.0
    total_errors = 0
    error_codes: dict[str, int] = {}

    for ev in events:
        etype = ev.get("type")
        if etype == "tool_start":
            tid = str(ev.get("id") or "")
            tool_starts[tid] = {
                "name": ev.get("name", ""),
                "arguments": ev.get("arguments", {}),
            }
        elif etype == "tool_end":
            tid = str(ev.get("id") or "")
            name = str(ev.get("name") or "unknown")
            is_err = bool(ev.get("is_error", False))
            code = str(ev.get("code") or "ok")
            dur = float(ev.get("duration_ms") or 0.0)
            total_tool_ms += dur
            stat = by_name.setdefault(name, {"calls": 0, "errors": 0, "total_ms": 0.0})
            stat["calls"] += 1
            stat["total_ms"] = round(stat["total_ms"] + dur, 2)
            if is_err:
                stat["errors"] += 1
                total_errors += 1
                error_codes[code] = error_codes.get(code, 0) + 1
            start_info = tool_starts.get(tid, {})
            args_preview = {}
            raw_args = start_info.get("arguments")
            if isinstance(raw_args, dict):
                for k, v in raw_args.items():
                    s = str(v)
                    args_preview[k] = s[:300] + ("..." if len(s) > 300 else "")
            timeline.append({
                "id": tid,
                "name": name,
                "is_error": is_err,
                "code": code,
                "duration_ms": round(dur, 2),
                "arguments": args_preview,
            })

    total_calls = len(timeline) or len(done_record.get("tool_calls") or [])
    return {
        "total_calls": total_calls,
        "total_errors": total_errors,
        "error_rate": round(total_errors / total_calls, 4) if total_calls > 0 else 0.0,
        "total_tool_ms": round(total_tool_ms, 2),
        "error_codes": error_codes,
        "by_tool": by_name,
        "timeline": timeline,
    }


@solver
def codepulse_container_solver(
    *,
    proxy: WireMeteringProxy,
    arm_name: str,
    harness_profile: str = "slim",
    tool_loading: str = "adaptive",
    provider_name: str = "dashscope-2-2",
    model_id: str = "deepseek-v4.1-flash-1214",
    context_window: int = 1_000_000,
    max_turns: int = 60,
    task_timeout_sec: int = 600,
    block_internet: bool = False,
    trace_dir: Path | None = None,
    extra_prompt_suffix: str = "",
) -> Solver:
    """Run unmodified CodePulse inside the Inspect Docker sandbox."""
    runtime_bytes = RUNTIME_TAR.read_bytes()
    src_bytes = SRC_TAR.read_bytes()

    async def solve(state: TaskState, _generate: Generate) -> TaskState:
        sb = sandbox()
        sample_id = str(state.sample_id)
        run_tag = _safe_tag(f"{arm_name}__{sample_id}")
        wall_start = time.monotonic()

        # 1. Inspect container working directory & verify runtime installation
        pwd_res = await sb.exec(["bash", "-lc", "pwd"])
        task_cwd = (pwd_res.stdout or "").strip() or "/app"

        check_rt = await sb.exec(["bash", "-c", "test -x /opt/codepulse-runtime/.venv/bin/python"])
        if not check_rt.success:
            await sb.write_file("/tmp/cp-runtime.tar.gz", runtime_bytes)
            await sb.write_file("/tmp/cp-src.tar.gz", src_bytes)
            unpack = await sb.exec([
                "bash", "-c",
                "set -e; tar -xzf /tmp/cp-runtime.tar.gz -C /; "
                "tar -xzf /tmp/cp-src.tar.gz -C /; "
                "rm -f /tmp/cp-runtime.tar.gz /tmp/cp-src.tar.gz",
            ], timeout=120)
            if not unpack.success:
                raise RuntimeError(
                    f"Failed to unpack CodePulse runtime in container: {unpack.stderr[:1000]}"
                )

        # 2. Write ephemeral CODEPULSE_HOME config pointing to host metering proxy
        proxy_url = proxy.container_base_url(run_tag)
        cfg_obj = {
            "providers": [
                {
                    "name": provider_name,
                    "provider": "dashscope",
                    "protocol": "openai-compat",
                    "model": model_id,
                    "base_url": proxy_url,
                    "api_key": proxy.proxy_token,
                    "context_window": context_window,
                    "prompt_cache": "auto",
                }
            ]
        }
        await sb.exec(["bash", "-c", "mkdir -p /tmp/cp-home"])
        await sb.write_file("/tmp/cp-home/config.yaml", yaml.safe_dump(cfg_obj, sort_keys=False))

        # 3. Write exact benchmark prompt to /tmp/cp-prompt.txt
        prompt_text = state.input_text
        if extra_prompt_suffix:
            prompt_text = f"{prompt_text}\n\n{extra_prompt_suffix}"
        await sb.write_file("/tmp/cp-prompt.txt", prompt_text)

        # 4. Run unmodified `python -m codepulse run` inside the container
        env_lines = [
            "export PYTHONPATH=/opt/codepulse-runtime/src",
            "export CODEPULSE_HOME=/tmp/cp-home",
            f"export CODEPULSE_HARNESS_PROFILE={harness_profile}",
            f"export CODEPULSE_TOOL_LOADING={tool_loading}",
            "export PYTHONUTF8=1",
            "export NO_PROXY=host.docker.internal,localhost,127.0.0.1",
            "export no_proxy=host.docker.internal,localhost,127.0.0.1",
        ]
        if block_internet:
            # Allow container -> host metering proxy while blackholing external internet (e.g. SWE-bench).
            env_lines.extend([
                "export HTTP_PROXY=http://127.0.0.1:9",
                "export HTTPS_PROXY=http://127.0.0.1:9",
                "export http_proxy=http://127.0.0.1:9",
                "export https_proxy=http://127.0.0.1:9",
            ])
        else:
            env_lines.extend([
                "unset HTTP_PROXY HTTPS_PROXY http_proxy https_proxy ALL_PROXY all_proxy || true",
            ])

        # Preserve SWE-bench conda testbed env on PATH if present and not already active.
        path_preamble = (
            'if [ -d /opt/miniconda3/envs/testbed/bin ] && '
            'case ":$PATH:" in *":/opt/miniconda3/envs/testbed/bin:"*) false ;; *) true ;; esac; then '
            'export PATH="/opt/miniconda3/envs/testbed/bin:$PATH"; '
            "fi"
        )
        run_cmd = (
            "set +e\n"
            + path_preamble + "\n"
            + "\n".join(env_lines) + "\n"
            f"/opt/codepulse-runtime/.venv/bin/python -m codepulse run "
            f"--cwd {json.dumps(task_cwd)} "
            f"--model {json.dumps(provider_name)} "
            f"--permission-mode bypassPermissions "
            f"--max-turns {int(max_turns)} "
            f"--timeout {int(task_timeout_sec)} "
            f"--no-mcp --no-session --output-format jsonl "
            f"- < /tmp/cp-prompt.txt > /tmp/cp-events.jsonl 2> /tmp/cp-stderr.log\n"
            "CP_RC=$?\n"
            "echo $CP_RC > /tmp/cp-rc.txt\n"
            "exit 0\n"
        )
        exec_res = await sb.exec(
            ["bash", "-lc", run_cmd],
            cwd=task_cwd,
            timeout=int(task_timeout_sec) + 90,
        )
        wall_sec = round(time.monotonic() - wall_start, 2)

        # 5. Retrieve JSONL events, exit code, and stderr
        raw_jsonl = ""
        raw_stderr = ""
        cp_exit_code = -1
        try:
            raw_jsonl = await sb.read_file("/tmp/cp-events.jsonl")
        except Exception:
            pass
        try:
            raw_stderr = await sb.read_file("/tmp/cp-stderr.log")
        except Exception:
            pass
        try:
            rc_text = (await sb.read_file("/tmp/cp-rc.txt")).strip()
            cp_exit_code = int(rc_text)
        except Exception:
            cp_exit_code = -1

        # Clean up ephemeral temp files (never touch task workspace files)
        await sb.exec(["bash", "-c", "rm -rf /tmp/cp-home /tmp/cp-prompt.txt /tmp/cp-events.jsonl /tmp/cp-stderr.log /tmp/cp-rc.txt"])

        events, done_record = _parse_jsonl(raw_jsonl)
        tool_summary = _summarize_tool_events(events, done_record)
        proxy_summary = proxy.summary_for(run_tag)
        proxy_requests = proxy.records_for(run_tag)

        answer = str(done_record.get("answer") or "")
        if not answer:
            text_chunks = [str(ev.get("text") or "") for ev in events if ev.get("type") == "text"]
            answer = "".join(text_chunks)

        sample_metrics: dict[str, Any] = {
            "arm": arm_name,
            "harness_profile": harness_profile,
            "tool_loading": tool_loading,
            "sample_id": sample_id,
            "run_tag": run_tag,
            "task_cwd": task_cwd,
            "wall_sec": wall_sec,
            "exec_success": exec_res.success,
            "codepulse_exit_code": cp_exit_code,
            "status": done_record.get("status", "unknown"),
            "outcome": done_record.get("outcome", "unknown"),
            "error": done_record.get("error", ""),
            "blocked_tools": done_record.get("blocked_tools", []),
            "spec_violations": done_record.get("spec_violations", []),
            "warnings": done_record.get("warnings", []),
            "completion_report": done_record.get("completion_report", {}),
            "codepulse_usage": done_record.get("usage", {}),
            "codepulse_duration_ms": done_record.get("duration_ms", 0.0),
            "tools": {k: v for k, v in tool_summary.items() if k != "timeline"},
            "proxy_summary": proxy_summary,
            "stderr_tail": raw_stderr[-2000:],
        }
        state.metadata["codepulse_metrics"] = sample_metrics

        if trace_dir is not None:
            trace_dir.mkdir(parents=True, exist_ok=True)
            trace_payload = {
                **sample_metrics,
                "answer": answer[:8000],
                "tool_timeline": tool_summary["timeline"],
                "proxy_requests": proxy_requests,
                "raw_events_count": len(events),
            }
            (trace_dir / f"{run_tag}.json").write_text(
                json.dumps(trace_payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

        state.output = ModelOutput.from_content(
            model=model_id,
            content=answer or f"[codepulse exit={cp_exit_code} status={sample_metrics['status']}]",
        )
        return state

    return solve
