"""Curated benchmark suites and unified experimental protocol definitions.

All task IDs come directly from official upstream datasets:
- Terminal-Bench 2.0 via ``inspect_harbor.terminal_bench_2`` (89 tasks total)
- SWE-bench Verified Mini via ``inspect_evals.swe_bench.swe_bench_verified_mini`` (50 tasks total)
"""
from __future__ import annotations

# 10 diverse Terminal-Bench 2.0 tasks spanning:
# log/data parsing, git recovery, security forensics, DB WAL recovery,
# sysadmin/services (openssl, nginx), Python async debugging, multi-source data,
# large-file context discipline, and vulnerability patching.
# Excludes GPU-required ML training & QEMU virtualization tasks to fit 6.65 GiB Docker RAM cleanly.
TB2_CURATED_10: list[str] = [
    "terminal-bench/log-summary-date-ranges",
    "terminal-bench/fix-git",
    "terminal-bench/git-leak-recovery",
    "terminal-bench/db-wal-recovery",
    "terminal-bench/openssl-selfsigned-cert",
    "terminal-bench/nginx-request-logging",
    "terminal-bench/cancel-async-tasks",
    "terminal-bench/multi-source-data-merger",
    "terminal-bench/large-scale-text-editing",
    "terminal-bench/fix-code-vulnerability",
]

# 6 balanced SWE-bench Verified Mini tasks (3 django + 3 sphinx).
SWE_MINI_CURATED_6: list[str] = [
    "django__django-11790",
    "django__django-11815",
    "django__django-11848",
    "sphinx-doc__sphinx-10323",
    "sphinx-doc__sphinx-10435",
    "sphinx-doc__sphinx-10466",
]

# 6 paired-control tasks (4 Terminal-Bench 2.0 + 2 SWE-bench Verified Mini)
# evaluated across:
#   1) CodePulse (slim)         — production Harness
#   2) CodePulse (minimal)      — built-in bare-model ablation profile
#   3) Inspect AI react()       — independent third-party ReAct baseline
TB2_PAIRED_4: list[str] = [
    "terminal-bench/log-summary-date-ranges",
    "terminal-bench/fix-git",
    "terminal-bench/cancel-async-tasks",
    "terminal-bench/large-scale-text-editing",
]

SWE_PAIRED_2: list[str] = [
    "django__django-11790",
    "sphinx-doc__sphinx-10323",
]

# Unified experimental protocol parameters (held constant across all arms).
PROTOCOL = {
    "provider_name": "dashscope-2-2",
    "model_id": "deepseek-v4.1-flash-1214",
    "context_window": 1_000_000,
    "max_turns": 60,
    "task_timeout_sec": 600,
    "verifier_timeout_sec": 300,
    "docker_memory_mb": 4096,
    "concurrency": 1,
}
