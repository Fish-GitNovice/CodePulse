"""Per-session live & historical model throughput, cache, latency, and cost telemetry."""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import math
import hashlib
from pathlib import Path
import json
import threading
import time

from codepulse.conversation import StreamUnits
from codepulse.metrics import AUXILIARY_PURPOSES, normalize_purpose
from codepulse.mutations import win_long_path
from codepulse.usage_stats import estimate_event_cost_usd
from codepulse.usage_events import TRACES, LEDGER, event_identity, missing_usage


_MAX_ARCHIVE_CACHE = 64
@dataclass(frozen=True)
class _ArchiveSummary:
    stamp: tuple
    telemetry: SessionTelemetry
    prefixes: dict[str, tuple[int, int, bytes, bool]]
    pending: dict[str, float]
    seen: frozenset[str]


_ARCHIVE_CACHE: OrderedDict[str, _ArchiveSummary] = OrderedDict()
_ARCHIVE_LOCK = threading.Lock()


def _safe_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)) and math.isfinite(value) and value > 0:
        return int(value)
    return 0


def _safe_float(value: object) -> float:
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)) and math.isfinite(value) and value > 0:
        return float(value)
    return 0.0


def format_speed_tps(tps: float, *, compact_zero: bool = False) -> str:
    """Format model output throughput as e.g. ``267.0 tok/s`` or ``-- tok/s``."""
    if not math.isfinite(tps) or tps <= 0.0:
        return "-- tok/s" if not compact_zero else "0.0 tok/s"
    return f"{tps:.1f} tok/s"


def format_speed_recent(tps: float) -> str:
    """Format recent speed concisely, stripping ``.0`` when near an integer."""
    if not math.isfinite(tps) or tps <= 0.0:
        return "-"
    rounded = round(tps, 1)
    if abs(rounded - round(rounded)) < 0.05:
        return f"{int(round(rounded))} tok/s"
    return f"{rounded:.1f} tok/s"


def format_duration_cn(ms: float) -> str:
    """Format elapsed duration in Chinese (e.g. ``8分7秒``, ``2.7秒``, ``0秒``)."""
    val = _safe_float(ms)
    if val <= 0.0:
        return "0秒"
    secs = val / 1000.0
    if secs < 60.0:
        if secs < 0.1:
            return "<0.1秒"
        return f"{secs:.1f}秒"
    total_secs = int(round(secs))
    hours, rem = divmod(total_secs, 3600)
    minutes, sec = divmod(rem, 60)
    if hours > 0:
        return f"{hours}小时{minutes}分{sec}秒"
    return f"{minutes}分{sec}秒"


def format_ttft_cn(ms: float) -> str:
    """Format Time-To-First-Token in Chinese seconds (e.g. ``2.6秒``) or ``-``."""
    val = _safe_float(ms)
    if val <= 0.0:
        return "-"
    secs = val / 1000.0
    if secs < 0.1:
        return "<0.1秒"
    return f"{secs:.1f}秒"


@dataclass(frozen=True)
class StepSample:
    """One completed model request step inside a session."""

    model: str
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    cache_read: int
    cache_write: int
    elapsed_ms: float
    ttft_ms: float = 0.0
    tok_per_sec: float = 0.0
    cache_hit_rate: float = 0.0
    cost_usd: float | None = None
    streaming: bool = True


@dataclass(frozen=True)
class TelemetrySummary:
    """Immutable view consumed by SpeedMeter and SessionStatsPopup."""

    turns: int = 0
    steps: int = 0
    actual_model: str = ""
    total_tokens: int = 0
    cost_usd: float | None = None
    avg_tps: float = 0.0
    peak_tps: float = 0.0
    latest_tps: float = 0.0
    recent_points: tuple[tuple[float, float, int, float], ...] = ()
    recent_avg_tps: float = 0.0
    last_output_tokens: int = 0
    last_ttft_ms: float = 0.0
    avg_ttft_ms: float = 0.0
    cache_hit_rate: float | None = None
    model_ms: float = 0.0
    tool_ms: float = 0.0
    is_streaming: bool = False
    has_live_sample: bool = False
    # Billable includes main, auxiliary and any confirmed, unattributed legacy balance.
    main_tokens: int = 0
    auxiliary_tokens: int = 0
    billable_total_tokens: int = 0
    auxiliary_cost_usd: float | None = None
    billable_cost_usd: float | None = None
    auxiliary_requests: int = 0
    usage_by_purpose: tuple[tuple[str, int, int, int], ...] = ()
    undated_tokens: int = 0


class SessionTelemetry:
    """Tracks live & historical throughput, latency, cache, and cost for one session."""

    def __init__(self) -> None:
        self.steps: list[StepSample] = []
        self.actual_model: str = ""
        self.last_request_model: str = ""
        self.last_request_provider: str = ""
        self.model_ms: float = 0.0
        self.tool_ms: float = 0.0
        self.counted_tool_ids: set[str] = set()
        self.total_fresh_input: int = 0
        self.recorded_input = 0
        self.undated_tokens = 0
        self.total_output: int = 0
        self.total_cached: int = 0
        self.total_cache_read: int = 0
        self.total_cost_usd: float = 0.0
        self.priced_requests: int = 0
        self.request_count: int = 0
        self.error_count: int = 0
        self.cancel_count: int = 0
        # Auxiliary LLM accounting (reply_review / compact / ui_review / memory) kept out of
        # foreground speed/TTFT curves while preserved in billable totals.
        self.auxiliary_fresh_input: int = 0
        self.auxiliary_output: int = 0
        self.auxiliary_cached: int = 0
        self.auxiliary_cache_read: int = 0
        self.auxiliary_cost_usd: float = 0.0
        self.auxiliary_priced_requests: int = 0
        self.auxiliary_request_count: int = 0
        self.usage_by_purpose: dict[str, list[int]] = {}

        # Active in-flight model step state
        self.in_flight: bool = False
        self.active_started_mono: float = 0.0
        self.active_first_output_mono: float | None = None
        self.active_last_delta_mono: float = 0.0
        self.active_ttft_ms: float = 0.0
        self.active_stream_tokens: int = 0
        self.active_stream_elapsed_ms: float = 0.0
        self._reset_estimate()

    def _reset_estimate(self) -> None:
        self._fallback_units = 0
        self._text_counter = StreamUnits()
        self._thinking_counter = StreamUnits()

    def clone(self) -> "SessionTelemetry":
        from copy import copy as shallow_copy

        copy = SessionTelemetry()
        copy.steps = list(self.steps)
        copy.actual_model = self.actual_model
        copy.last_request_model = self.last_request_model
        copy.last_request_provider = self.last_request_provider
        copy.model_ms = self.model_ms
        copy.tool_ms = self.tool_ms
        copy.counted_tool_ids = set(self.counted_tool_ids)
        copy.total_fresh_input = self.total_fresh_input
        copy.recorded_input = self.recorded_input
        copy.undated_tokens = self.undated_tokens
        copy.total_output = self.total_output
        copy.total_cached = self.total_cached
        copy.total_cache_read = self.total_cache_read
        copy.total_cost_usd = self.total_cost_usd
        copy.priced_requests = self.priced_requests
        copy.request_count = self.request_count
        copy.error_count = self.error_count
        copy.cancel_count = self.cancel_count
        copy.auxiliary_fresh_input = self.auxiliary_fresh_input
        copy.auxiliary_output = self.auxiliary_output
        copy.auxiliary_cached = self.auxiliary_cached
        copy.auxiliary_cache_read = self.auxiliary_cache_read
        copy.auxiliary_cost_usd = self.auxiliary_cost_usd
        copy.auxiliary_priced_requests = self.auxiliary_priced_requests
        copy.auxiliary_request_count = self.auxiliary_request_count
        copy.usage_by_purpose = {k: list(v) for k, v in self.usage_by_purpose.items()}
        copy.in_flight = self.in_flight
        copy.active_started_mono = self.active_started_mono
        copy.active_first_output_mono = self.active_first_output_mono
        copy.active_last_delta_mono = self.active_last_delta_mono
        copy.active_ttft_ms = self.active_ttft_ms
        copy.active_stream_tokens = self.active_stream_tokens
        copy.active_stream_elapsed_ms = self.active_stream_elapsed_ms
        copy._fallback_units = self._fallback_units
        copy._text_counter = shallow_copy(self._text_counter)
        copy._thinking_counter = shallow_copy(self._thinking_counter)
        return copy

    def begin_step(self, *, started_mono: float | None = None) -> None:
        now = time.monotonic() if started_mono is None else float(started_mono)
        if self.in_flight and self.active_started_mono > 0.0:
            # Guard against an unclosed step if a transport retry replaced it silently.
            self.model_ms += max(0.0, (now - self.active_started_mono) * 1000.0)
        self.in_flight = True
        self.request_count = max(self.request_count, len(self.steps)) + 1
        self.active_started_mono = now
        self.active_first_output_mono = None
        self.active_last_delta_mono = 0.0
        self.active_ttft_ms = 0.0
        self.active_stream_tokens = 0
        self.active_stream_elapsed_ms = 0.0
        self._reset_estimate()

    def reset_active_step(self) -> None:
        """Reset live stream accumulators on mid-step retry (``reset_text``)."""
        now = time.monotonic()
        if self.in_flight and self.active_started_mono > 0.0:
            self.model_ms += max(0.0, (now - self.active_started_mono) * 1000.0)
        self.in_flight = True
        self.active_started_mono = now
        self.active_first_output_mono = None
        self.active_last_delta_mono = 0.0
        self.active_ttft_ms = 0.0
        self.active_stream_tokens = 0
        self.active_stream_elapsed_ms = 0.0
        self._reset_estimate()

    def note_stream_delta(
        self,
        *,
        text: str = "",
        thinking: str = "",
        has_tool: bool = False,
        stream_output_tokens: int = 0,
        stream_elapsed_ms: float = 0.0,
        ttft_ms: float = 0.0,
        now_mono: float | None = None,
    ) -> bool:
        """Record live streaming delta; returns True if visible speed metrics changed."""
        now = time.monotonic() if now_mono is None else float(now_mono)
        if not self.in_flight:
            self.begin_step(started_mono=now)

        changed = False
        has_output = bool(text or thinking or has_tool or stream_output_tokens > 0)
        if has_output and self.active_first_output_mono is None:
            self.active_first_output_mono = now
            if ttft_ms > 0.0:
                self.active_ttft_ms = float(ttft_ms)
            elif self.active_started_mono > 0.0:
                self.active_ttft_ms = max(0.0, (now - self.active_started_mono) * 1000.0)
            changed = True
        elif ttft_ms > 0.0 and self.active_ttft_ms <= 0.0:
            self.active_ttft_ms = float(ttft_ms)
            changed = True

        if text:
            self._fallback_units += self._text_counter.feed(text)
        if thinking:
            self._fallback_units += self._thinking_counter.feed(thinking)

        tokens = int(stream_output_tokens) if stream_output_tokens > 0 else self._fallback_units
        if tokens > self.active_stream_tokens:
            self.active_stream_tokens = tokens
            self.active_last_delta_mono = now
            changed = True
        elif text or thinking or has_tool:
            self.active_last_delta_mono = now

        if stream_elapsed_ms > 0.0:
            if stream_elapsed_ms > self.active_stream_elapsed_ms:
                self.active_stream_elapsed_ms = float(stream_elapsed_ms)
                changed = True
        elif self.active_started_mono > 0.0:
            elapsed = max(0.0, (now - self.active_started_mono) * 1000.0)
            if elapsed > self.active_stream_elapsed_ms:
                self.active_stream_elapsed_ms = elapsed
                changed = True

        return changed

    def finish_step(
        self,
        *,
        model: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read: int = 0,
        cache_write: int = 0,
        input_includes_cache: bool = False,
        elapsed_ms: float = 0.0,
        ttft_ms: float = 0.0,
        now_mono: float | None = None,
    ) -> None:
        """Finalize one completed model step with authoritative usage & timing."""
        now = time.monotonic() if now_mono is None else float(now_mono)
        eff_elapsed = _safe_float(elapsed_ms)
        if eff_elapsed <= 0.0 and self.in_flight and self.active_started_mono > 0.0:
            eff_elapsed = max(0.0, (now - self.active_started_mono) * 1000.0)
        eff_ttft = _safe_float(ttft_ms) or self.active_ttft_ms

        raw_in = _safe_int(input_tokens)
        out = _safe_int(output_tokens)
        if out <= 0 and self.active_stream_tokens > 0:
            out = self.active_stream_tokens
        c_read = _safe_int(cache_read)
        c_write = _safe_int(cache_write)
        cached = c_read + c_write
        fresh_in = max(0, raw_in - cached) if input_includes_cache else raw_in

        clean_model = (model or "").strip()
        if clean_model:
            self.actual_model = clean_model
        eff_model = clean_model or self.actual_model

        # Prefer pure token generation window (excluding TTFT) so short steps with
        # normal network/prefill latency do not falsely report single-digit tok/s.
        gen_ms = eff_elapsed - eff_ttft if (0.0 < eff_ttft < eff_elapsed) else eff_elapsed
        tps = 0.0
        if out > 0:
            if gen_ms >= 80.0:
                tps = out / (gen_ms / 1000.0)
            elif eff_elapsed >= 80.0:
                tps = out / (eff_elapsed / 1000.0)
        in_pool = fresh_in + cached
        hit_rate = (c_read / in_pool) if in_pool > 0 else 0.0
        cost = estimate_event_cost_usd(eff_model, fresh_in, out, cached) if eff_model else None

        self.steps.append(
            StepSample(
                model=eff_model,
                input_tokens=fresh_in,
                output_tokens=out,
                cached_tokens=cached,
                cache_read=c_read,
                cache_write=c_write,
                elapsed_ms=eff_elapsed,
                ttft_ms=eff_ttft,
                tok_per_sec=tps,
                cache_hit_rate=hit_rate,
                cost_usd=cost,
                streaming=True,
            )
        )
        # Live steps were counted on begin_step. Historical responses arrive
        # without a begin event and must count even after errors or missing usage.
        if not self.in_flight:
            self.request_count += 1
        self.request_count = max(self.request_count, len(self.steps))
        self.model_ms += eff_elapsed
        self.total_fresh_input += fresh_in
        self.recorded_input += raw_in
        self.total_output += out
        self.total_cached += cached
        self.total_cache_read += c_read
        if cost is not None:
            self.total_cost_usd += cost
            self.priced_requests += 1

        self.in_flight = False
        self.active_started_mono = 0.0
        self.active_first_output_mono = None
        self.active_last_delta_mono = 0.0
        self.active_ttft_ms = 0.0
        self.active_stream_tokens = 0
        self.active_stream_elapsed_ms = 0.0
        self._reset_estimate()

    def cancel_or_fail_step(self, *, elapsed_ms: float = 0.0, now_mono: float | None = None) -> None:
        if not self.in_flight:
            return
        now = time.monotonic() if now_mono is None else float(now_mono)
        eff_elapsed = _safe_float(elapsed_ms)
        if eff_elapsed <= 0.0 and self.active_started_mono > 0.0:
            eff_elapsed = max(0.0, (now - self.active_started_mono) * 1000.0)
        self.model_ms += eff_elapsed
        self.in_flight = False
        self.active_started_mono = 0.0
        self.active_first_output_mono = None
        self.active_last_delta_mono = 0.0
        self.active_ttft_ms = 0.0
        self.active_stream_tokens = 0
        self.active_stream_elapsed_ms = 0.0
        self._reset_estimate()

    def note_tool_end(self, tool_id: str, duration_ms: float | None) -> bool:
        val = _safe_float(duration_ms)
        if val <= 0.0:
            return False
        if tool_id:
            if tool_id in self.counted_tool_ids:
                return False
            self.counted_tool_ids.add(tool_id)
        self.tool_ms += val
        return True

    def seed_legacy_usage(self, usage: tuple[int, int, int, int], *, model: str = "") -> None:
        """Reconcile the cumulative snapshot without fabricating steps or timing samples."""
        if self.steps or self.auxiliary_fresh_input or self.auxiliary_cached or self.auxiliary_output:
            self.undated_tokens = sum(missing_usage(
                usage, self.recorded_input, self.total_output + self.auxiliary_output,
            ))
            return
        if any((self.total_fresh_input, self.total_output, self.total_cached)):
            return
        in_tok, out_tok, c_read, c_write = (max(0, int(v or 0)) for v in usage)
        cached = c_read + c_write
        if not any((in_tok, out_tok, cached)):
            return
        fresh_in = max(0, in_tok - cached) if in_tok >= cached else in_tok
        self.total_fresh_input = fresh_in
        self.total_output = out_tok
        self.total_cached = cached
        self.total_cache_read = c_read
        clean_model = (model or "").strip()
        if clean_model and not self.actual_model:
            self.actual_model = clean_model
        cost = estimate_event_cost_usd(self.actual_model, fresh_in, out_tok, cached) if self.actual_model else None
        if cost is not None:
            self.total_cost_usd = cost
            self.priced_requests = 1

    STREAM_STALL_SECONDS = 4.0

    def is_streaming_stalled(self, *, threshold_sec: float | None = None, now_mono: float | None = None) -> bool:
        """Return True while an in-flight step has stopped receiving new deltas past threshold."""
        if not self.in_flight or self.active_last_delta_mono <= 0.0:
            return False
        limit = self.STREAM_STALL_SECONDS if threshold_sec is None else max(0.0, float(threshold_sec))
        now = time.monotonic() if now_mono is None else float(now_mono)
        return (now - self.active_last_delta_mono) >= limit

    def live_speed_tps(self, *, now_mono: float | None = None) -> float:
        if not self.in_flight or self.active_stream_tokens < 2:
            return 0.0
        now = time.monotonic() if now_mono is None else float(now_mono)
        if self.active_first_output_mono is not None:
            # Stop diluting the displayed rate once no new delta has arrived past the stall window.
            effective_now = (
                self.active_last_delta_mono
                if self.is_streaming_stalled(now_mono=now)
                else now
            )
            gen_ms = max(0.0, (effective_now - self.active_first_output_mono) * 1000.0)
            if self.active_stream_elapsed_ms > 0.0 and self.active_ttft_ms > 0.0:
                stream_gen = self.active_stream_elapsed_ms - self.active_ttft_ms
                if stream_gen > gen_ms:
                    gen_ms = stream_gen
        else:
            elapsed = self.active_stream_elapsed_ms
            if elapsed <= 0.0 and self.active_started_mono > 0.0:
                elapsed = max(0.0, (now - self.active_started_mono) * 1000.0)
            gen_ms = (elapsed - self.active_ttft_ms) if (0.0 < self.active_ttft_ms < elapsed) else elapsed
        if gen_ms < 80.0:
            return 0.0
        return self.active_stream_tokens / (gen_ms / 1000.0)

    def current_speed_tps(self, *, now_mono: float | None = None) -> float:
        live = self.live_speed_tps(now_mono=now_mono)
        if live > 0.0:
            return live
        for step in reversed(self.steps):
            if step.tok_per_sec > 0.0:
                return step.tok_per_sec
        return 0.0

    def is_streaming_live(self) -> bool:
        return bool(self.in_flight and self.active_stream_tokens > 0)

    def note_auxiliary_usage(
        self,
        *,
        purpose: str,
        model: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read: int = 0,
        cache_write: int = 0,
        input_includes_cache: bool = False,
        elapsed_ms: float = 0.0,
        usage_available: bool = True,
    ) -> None:
        """Record an auxiliary LLM call (compact / reply_review / ui_review / memory) in billable totals."""
        norm_purpose = normalize_purpose(purpose)
        self.model_ms += _safe_float(elapsed_ms)
        self.auxiliary_request_count += 1
        bucket = self.usage_by_purpose.setdefault(norm_purpose, [0, 0, 0])
        bucket[0] += 1
        if not usage_available:
            return
        in_tok = _safe_int(input_tokens)
        out_tok = _safe_int(output_tokens)
        c_read = _safe_int(cache_read)
        c_write = _safe_int(cache_write)
        cached = c_read + c_write
        fresh = max(0, in_tok - cached) if input_includes_cache else in_tok
        self.auxiliary_fresh_input += fresh
        self.recorded_input += in_tok
        self.auxiliary_output += out_tok
        self.auxiliary_cached += cached
        self.auxiliary_cache_read += c_read
        bucket[1] += fresh + cached
        bucket[2] += out_tok
        cost = estimate_event_cost_usd(model, fresh, out_tok, cached) if model else None
        if cost is not None:
            self.auxiliary_cost_usd += cost
            self.auxiliary_priced_requests += 1

    def snapshot(
        self,
        *,
        turns: int = 0,
        fallback_model: str = "",
        recent_limit: int = 20,
        now_mono: float | None = None,
    ) -> TelemetrySummary:
        now = time.monotonic() if now_mono is None else float(now_mono)
        timed_steps = [s for s in self.steps if s.output_tokens > 0 and s.tok_per_sec > 0.0]
        total_out_timed = sum(s.output_tokens for s in timed_steps)
        total_gen_sec = sum(
            ((s.elapsed_ms - s.ttft_ms) if (0.0 < s.ttft_ms < s.elapsed_ms and (s.elapsed_ms - s.ttft_ms) >= 80.0) else s.elapsed_ms) / 1000.0
            for s in timed_steps
        )
        avg_tps = (total_out_timed / total_gen_sec) if total_gen_sec > 0.0 else 0.0
        peak_tps = max((s.tok_per_sec for s in timed_steps), default=0.0)

        live_tps = self.live_speed_tps(now_mono=now)
        latest_tps = live_tps if live_tps > 0.0 else next(
            (s.tok_per_sec for s in reversed(self.steps) if s.tok_per_sec > 0.0),
            0.0,
        )
        if live_tps > peak_tps:
            peak_tps = live_tps

        # Build recent chart samples: (tok_per_sec, cache_hit_pct, output_tokens, ttft_ms)
        points: list[tuple[float, float, int, float]] = [
            (s.tok_per_sec, s.cache_hit_rate * 100.0, s.output_tokens, s.ttft_ms)
            for s in self.steps[-max(1, int(recent_limit)):]
            if s.output_tokens > 0 or s.elapsed_ms > 0.0
        ]
        if live_tps > 0.0:
            last_hit_pct = points[-1][1] if points else 0.0
            points.append((live_tps, last_hit_pct, self.active_stream_tokens, self.active_ttft_ms))
            if len(points) > recent_limit:
                points = points[-recent_limit:]

        speed_pts = [p[0] for p in points if p[0] > 0.0]
        recent_avg_tps = (sum(speed_pts) / len(speed_pts)) if speed_pts else 0.0

        last_out = self.active_stream_tokens if self.is_streaming_live() else (
            self.steps[-1].output_tokens if self.steps else 0
        )
        last_ttft = self.active_ttft_ms if (self.in_flight and self.active_ttft_ms > 0.0) else (
            self.steps[-1].ttft_ms if self.steps else 0.0
        )
        ttft_values = [s.ttft_ms for s in self.steps if s.ttft_ms > 0.0]
        if self.in_flight and self.active_ttft_ms > 0.0:
            ttft_values.append(self.active_ttft_ms)
        avg_ttft = (sum(ttft_values) / len(ttft_values)) if ttft_values else 0.0

        live_out = self.active_stream_tokens if self.in_flight else 0
        total_tokens = self.total_fresh_input + self.total_output + self.total_cached + live_out
        aux_tokens = self.auxiliary_fresh_input + self.auxiliary_output + self.auxiliary_cached
        billable_total = total_tokens + aux_tokens + self.undated_tokens
        main_cost = self.total_cost_usd if self.priced_requests > 0 else None
        aux_cost = self.auxiliary_cost_usd if self.auxiliary_priced_requests > 0 else None
        billable_cost = (
            (self.total_cost_usd if self.priced_requests > 0 else 0.0)
            + (self.auxiliary_cost_usd if self.auxiliary_priced_requests > 0 else 0.0)
            if (self.priced_requests > 0 or self.auxiliary_priced_requests > 0)
            else None
        )
        purpose_rows: list[tuple[str, int, int, int]] = []
        main_in = self.total_fresh_input + self.total_cached
        main_steps = max(len(self.steps), self.request_count)
        if main_steps > 0 or main_in > 0 or self.total_output > 0:
            purpose_rows.append(("main", main_steps, main_in, self.total_output))
        for p_name in sorted(self.usage_by_purpose):
            p_req, p_in, p_out = self.usage_by_purpose[p_name]
            purpose_rows.append((p_name, p_req, p_in, p_out))
        in_pool = self.total_fresh_input + self.total_cached
        cache_hit = (self.total_cache_read / in_pool) if in_pool > 0 else None

        live_model_ms = (
            max(0.0, (now - self.active_started_mono) * 1000.0)
            if (self.in_flight and self.active_started_mono > 0.0)
            else 0.0
        )

        clean_model = self.actual_model or (fallback_model or "").strip()
        if "/" in clean_model:
            clean_model = clean_model.rsplit("/", 1)[-1]

        return TelemetrySummary(
            turns=max(0, int(turns)),
            steps=max(len(self.steps), self.request_count),
            actual_model=clean_model,
            total_tokens=total_tokens + self.undated_tokens,
            undated_tokens=self.undated_tokens,
            cost_usd=main_cost,
            avg_tps=avg_tps,
            peak_tps=peak_tps,
            latest_tps=latest_tps,
            recent_points=tuple(points),
            recent_avg_tps=recent_avg_tps,
            last_output_tokens=last_out,
            last_ttft_ms=last_ttft,
            avg_ttft_ms=avg_ttft,
            cache_hit_rate=cache_hit,
            model_ms=self.model_ms + live_model_ms,
            tool_ms=self.tool_ms,
            is_streaming=self.is_streaming_live(),
            has_live_sample=latest_tps > 0.0,
            main_tokens=total_tokens,
            auxiliary_tokens=aux_tokens,
            billable_total_tokens=billable_total,
            auxiliary_cost_usd=aux_cost,
            billable_cost_usd=billable_cost,
            auxiliary_requests=self.auxiliary_request_count,
            usage_by_purpose=tuple(purpose_rows),
        )


def requests_file_stamp(session_dir: Path) -> tuple | None:
    stamps = []
    for name in (*TRACES, LEDGER):
        try:
            st = win_long_path(session_dir / name).stat()
        except OSError:
            continue
        stamps.append((name, st.st_mtime_ns, st.st_size))
    return tuple(stamps) or None


def _timeline_delta(session_dir, stamp, cached):
    """Replay each response once, retaining timings from the richer trace when present."""
    prefixes = {}
    seen = set(cached.seen) if cached else set()
    rows = []
    if cached and cached.prefixes.keys() - {name for name, _, _ in stamp}:
        return None
    for name, _, size in stamp:
        with win_long_path(session_dir / name).open("rb") as fh:
            digest = hashlib.blake2b()
            count, complete = 0, True
            if cached and name in cached.prefixes:
                remaining, count, previous, complete = cached.prefixes[name]
                if not complete or size < remaining:
                    return None
                while remaining:
                    chunk = fh.read(min(remaining, 256 * 1024))
                    if not chunk:
                        return None
                    digest.update(chunk)
                    remaining -= len(chunk)
                if digest.digest() != previous:
                    return None
            for raw in fh:
                digest.update(raw)
                complete = raw.endswith(b"\n")
                count += 1
                if not any(key in raw for key in (b'"first_output"', b'"tool_timing"', b'"response"', b'"request_error"')):
                    continue
                line = raw.decode("utf-8", errors="ignore")
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                event = rec.get("event")
                if event in ("request_error", "response"):
                    key = event_identity(rec, line, count - 1)
                    if key in seen:
                        continue
                    seen.add(key)
                elif event not in ("first_output", "tool_timing"):
                    continue
                rows.append(rec)
            prefixes[name] = (fh.tell(), count, digest.digest(), complete)
    if len(stamp) > 1:
        rows.sort(key=lambda row: _safe_float(row.get("time")))
    return rows, prefixes, frozenset(seen)


def load_session_telemetry(
    session_dir: Path,
    *,
    fallback_usage: tuple[int, int, int, int] | None = None,
    fallback_model: str = "",
) -> SessionTelemetry:
    """Restore session metrics across log rotation, trimming and incremental appends."""
    stamp = requests_file_stamp(session_dir)
    cache_key = str(session_dir)
    if stamp is not None:
        with _ARCHIVE_LOCK:
            cached = _ARCHIVE_CACHE.get(cache_key)
            if cached is not None and cached.stamp == stamp:
                _ARCHIVE_CACHE.move_to_end(cache_key)
        if cached is not None and cached.stamp == stamp:
            telemetry = cached.telemetry.clone()
            if fallback_usage is not None:
                telemetry.seed_legacy_usage(fallback_usage, model=fallback_model)
            return telemetry

    telemetry = SessionTelemetry()
    if stamp is not None:
        try:
            delta = _timeline_delta(session_dir, stamp, cached)
            if delta is None:
                cached = None
                delta = _timeline_delta(session_dir, stamp, None)
            rows, prefixes, seen = delta
            if cached:
                telemetry = cached.telemetry.clone()
            first_output_by_req = cached.pending.copy() if cached else {}
            for rec in rows:
                ev_type = rec.get("event")
                if ev_type == "first_output":
                    req_id = str(rec.get("request_id") or "")
                    if req_id and req_id not in first_output_by_req:
                        first_output_by_req[req_id] = _safe_float(rec.get("elapsed_ms"))
                elif ev_type == "tool_timing":
                    tool_id = str(rec.get("tool_id") or "")
                    telemetry.note_tool_end(tool_id, _safe_float(rec.get("run_ms")))
                elif ev_type == "request_error":
                    first_output_by_req.pop(str(rec.get("request_id") or ""), None)
                    purpose = normalize_purpose(rec.get("purpose"))
                    is_cancel = str(rec.get("error_type") or "") in {"CancelledError", "KeyboardInterrupt", "GeneratorExit"}
                    if purpose in AUXILIARY_PURPOSES:
                        telemetry.note_auxiliary_usage(
                            purpose=purpose,
                            elapsed_ms=_safe_float(rec.get("elapsed_ms")),
                            usage_available=False,
                        )
                    else:
                        telemetry.request_count += 1
                        telemetry.model_ms += _safe_float(rec.get("elapsed_ms"))
                        if is_cancel:
                            telemetry.cancel_count += 1
                        else:
                            telemetry.error_count += 1
                elif ev_type == "response":
                    req_id = str(rec.get("request_id") or "")
                    ttft = first_output_by_req.pop(req_id, 0.0) if req_id else 0.0
                    req_model = str(rec.get("model") or "").strip()
                    req_provider = str(rec.get("provider") or "").strip()
                    model = str(rec.get("response_model") or req_model or "").strip()
                    elapsed = _safe_float(rec.get("elapsed_ms"))
                    purpose = normalize_purpose(rec.get("purpose"))
                    if purpose in AUXILIARY_PURPOSES:
                        telemetry.note_auxiliary_usage(
                            purpose=purpose,
                            model=model,
                            input_tokens=_safe_int(rec.get("input_tokens")),
                            output_tokens=_safe_int(rec.get("output_tokens")),
                            cache_read=_safe_int(rec.get("cache_read")),
                            cache_write=_safe_int(rec.get("cache_write")),
                            input_includes_cache=bool(rec.get("input_includes_cache") is True),
                            elapsed_ms=elapsed,
                            usage_available=(rec.get("usage_available") is not False),
                        )
                        continue
                    if req_model or model:
                        telemetry.last_request_model = req_model or model
                    if req_provider:
                        telemetry.last_request_provider = req_provider
                    if rec.get("usage_available") is False:
                        telemetry.request_count += 1
                        telemetry.model_ms += elapsed
                        if model:
                            telemetry.actual_model = model
                        continue
                    telemetry.finish_step(
                        model=model,
                        input_tokens=_safe_int(rec.get("input_tokens")),
                        output_tokens=_safe_int(rec.get("output_tokens")),
                        cache_read=_safe_int(rec.get("cache_read")),
                        cache_write=_safe_int(rec.get("cache_write")),
                        input_includes_cache=bool(rec.get("input_includes_cache") is True),
                        elapsed_ms=elapsed,
                        ttft_ms=ttft,
                    )
        except OSError:
            stamp = None

    # Cache only the source log. Sidecar usage and the current model may
    # change without any new line in requests.jsonl.
    if stamp is not None and requests_file_stamp(session_dir) == stamp:
        snapshot = telemetry.clone()
        with _ARCHIVE_LOCK:
            _ARCHIVE_CACHE[cache_key] = _ArchiveSummary(
                stamp, snapshot, prefixes, first_output_by_req, seen)
            _ARCHIVE_CACHE.move_to_end(cache_key)
            while len(_ARCHIVE_CACHE) > _MAX_ARCHIVE_CACHE:
                _ARCHIVE_CACHE.popitem(last=False)
    if fallback_usage is not None:
        telemetry.seed_legacy_usage(fallback_usage, model=fallback_model)
    return telemetry
