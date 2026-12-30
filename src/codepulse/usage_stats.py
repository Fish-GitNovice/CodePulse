"""Local token usage, health, cost, and speed telemetry across CodePulse projects."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import time
from typing import Iterable

from codepulse.mutations import win_long_path
from codepulse.usage_events import LEDGER, TRACES, event_identity, missing_usage
from codepulse.sessions import USAGE_FILE_NAME, read_usage

RANGE_CHOICES: tuple[tuple[str, str, int | None], ...] = (
    ("day", "今天", 1),
    ("last_24h", "最近 24 小时", 1),
    ("yesterday", "昨天", 1),
    ("this_week", "本周", 7),
    ("this_month", "本月", 30),
    ("last_30d", "最近 30 天", 30),
    ("all", "全部时间", None),
    ("custom", "自定义", None),
)

HEATMAP_DAYS = 29
HEATMAP_SLOTS = 7  # 7 time-of-day blocks across 24h (matches PowerTools 7-row heatmap)

# Reference public API pricing in USD per 1M tokens: (input_fresh, output, cache_read)
_MODEL_PRICING_PER_M: tuple[tuple[tuple[str, ...], tuple[float, float, float]], ...] = (
    (("claude-opus", "opus-4", "opus-5"), (15.0, 75.0, 1.5)),
    (("claude-sonnet", "sonnet-4", "sonnet-3"), (3.0, 15.0, 0.3)),
    (("claude-haiku", "haiku"), (0.8, 4.0, 0.08)),
    (("gpt-5", "codex"), (2.5, 10.0, 0.25)),
    (("gpt-4.1-mini", "gpt-4o-mini", "o4-mini", "o3-mini"), (0.4, 1.6, 0.1)),
    (("gpt-4.1", "gpt-4o", "o3", "o1"), (2.5, 10.0, 0.625)),
    (("gemini-4-hydrogen", "gemini-2.5-pro", "gemini-3-pro", "gemini-4-pro"), (1.25, 10.0, 0.125)),
    (("gemini-4-neon", "gemini-2.5-flash", "gemini-3-flash", "gemini-flash"), (0.3, 2.5, 0.03)),
    (("gemini-4-argon",), (0.6, 4.0, 0.06)),
    (("deepseek-r1", "deepseek-reasoner"), (0.55, 2.19, 0.14)),
    (("deepseek-chat", "deepseek-v3"), (0.28, 0.42, 0.028)),
    (("qwen3", "qwen-max", "qwen-plus", "qwen"), (0.25, 0.8, 0.05)),
    (("glm-5", "glm-4"), (0.35, 1.2, 0.07)),
)


def _model_matches_pattern(low: str, pattern: str) -> bool:
    if pattern not in low:
        return False
    if pattern in {"o1", "o3"}:
        # Avoid false matches inside unrelated tokens like "pro1" or "foo3"
        import re
        return re.search(rf"(?:^|[^a-z0-9]){re.escape(pattern)}(?:$|[^a-z0-9])", low) is not None
    return True


# https://api-docs.deepseek.com/{zh-cn/,}quick_start/pricing/ (2026-12)
# Peak (uncached input, output, cached input) per million. USD is a separate tariff.
_DEEPSEEK_PEAK = {
    "flash": {"CNY": (2.0, 8.0, 0.04), "USD": (0.30, 1.20, 0.006)},
    "pro": {"CNY": (9.0, 27.0, 0.30), "USD": (1.32, 3.96, 0.044)},
}
# State Council public holiday schedules, inclusive MMDD ranges. Weekends are always off-peak.
_CN_HOLIDAYS = {
    2026: ((101, 103), (215, 223), (404, 406), (501, 505), (619, 621), (925, 927), (1001, 1007)),
    2027: ((101, 103), (205, 213), (403, 405), (501, 505), (609, 609), (915, 915), (1001, 1007)),
}
_APPROX_CNY_PER_USD = 7.2


@dataclass(frozen=True)
class ModelPrice:
    fresh: float
    output: float
    cached: float
    basis: str

    def cost(self, fresh: int, output: int, cached: int) -> float:
        return (max(0, fresh) * self.fresh + max(0, output) * self.output + max(0, cached) * self.cached) / 1_000_000


@lru_cache(maxsize=512)
def _static_model_price(low: str, currency: str) -> ModelPrice | None:
    for patterns, (fresh, output, cached) in _MODEL_PRICING_PER_M:
        if any(_model_matches_pattern(low, pat) for pat in patterns):
            scale = _APPROX_CNY_PER_USD if currency == "CNY" else 1.0
            basis = f"参考价 · 美元兑人民币约 {scale:g}" if currency == "CNY" else "参考价"
            return ModelPrice(fresh * scale, output * scale, cached * scale, basis)
    return None


def model_price(model: str, currency: str, timestamp: float | None = None) -> ModelPrice | None:
    low = (model or "").strip().lower()
    if currency not in {"USD", "CNY"} or not low:
        return None
    name = low.rsplit("/", 1)[-1]
    series = ""
    if name in {"deepseek-flash", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp", "deepseek-v4.1-flash", "deepseek-v4.1-flash-1214"}:
        series = "flash"
    elif name in {"deepseek-v4-pro", "deepseek-v4-pro-0813"}:
        series = "pro"
    if series:
        try:
            dt = datetime.fromtimestamp(timestamp if timestamp is not None else time.time(), timezone(timedelta(hours=8)))
        except (ValueError, OverflowError, OSError):
            return None
        mmdd = dt.month * 100 + dt.day
        holiday = any(start <= mmdd <= end for start, end in _CN_HOLIDAYS.get(dt.year, ()))
        peak = dt.weekday() < 5 and not holiday and (9 <= dt.hour < 12 or 14 <= dt.hour < 18)
        scale = 1.0 if peak else 0.5
        basis = "高峰" if peak else "空闲"
        if dt.year not in _CN_HOLIDAYS:
            basis += "（未校正节假日）"
        fresh, output, cached = _DEEPSEEK_PEAK[series][currency]
        return ModelPrice(fresh * scale, output * scale, cached * scale, basis)
    return _static_model_price(low, currency)


def estimate_event_cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int,
    *,
    timestamp: float | None = None,
) -> float | None:
    """Estimate reference API cost in USD from public per-1M token rates, or None if unknown."""
    price = model_price(model, "USD", timestamp)
    return price.cost(input_tokens, output_tokens, cached_tokens) if price else None


@dataclass(frozen=True)
class UsageEvent:
    """A request outcome, or an undated historical balance (empty day, zero requests)."""

    timestamp: float
    day: str
    hour: int
    project_path: str
    project_name: str
    session_id: str
    model: str
    provider: str
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    reasoning_tokens: int
    requests: int = 1
    elapsed_ms: float = 0.0
    is_error: bool = False
    error_type: str = ""
    cost_usd: float | None = None
    http_status: int | None = None
    error_code: str = ""
    is_timeout: bool = False

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens + self.cached_tokens


@dataclass(frozen=True)
class ModelUsageRow:
    model: str
    display_name: str
    total_tokens: int
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    reasoning_tokens: int
    requests: int
    share: float
    cost_usd: float | None = None
    priced_requests: int = 0
    avg_elapsed_ms: float = 0.0
    avg_tok_per_sec: float = 0.0
    peak_tok_per_sec: float = 0.0
    cache_hit_rate: float = 0.0
    error_requests: int = 0
    sessions: int = 0
    timeout_requests: int = 0
    error_by_status: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class ModelHealthRow:
    model: str
    display_name: str
    days: tuple[tuple[str, int, int], ...]  # (day_str, success_count, error_count)
    success_rate: float
    total_requests: int


@dataclass(frozen=True)
class DailyUsageRow:
    day: str
    total_tokens: int
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    reasoning_tokens: int
    requests: int
    sessions: int
    model_breakdown: tuple[tuple[str, int], ...] = ()
    title: str = ""
    cost_usd: float = 0.0


@dataclass(frozen=True)
class ProjectUsageRow:
    project_path: str
    project_name: str
    total_tokens: int
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    reasoning_tokens: int
    requests: int
    sessions: int
    share: float
    model_count: int = 0
    cost_usd: float = 0.0
    daily_tokens: tuple[int, ...] = ()
    daily_requests: tuple[int, ...] = ()
    daily_cost: tuple[float, ...] = ()


@dataclass(frozen=True)
class SessionUsageRow:
    project_path: str
    project_name: str
    session_id: str
    title: str
    model: str
    total_tokens: int
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    requests: int
    updated_at: float


@dataclass(frozen=True)
class UsageDataset:
    """Raw scanned usage events plus pre-computed quick window totals and streaks."""

    events: tuple[UsageEvent, ...]
    scanned_at: float
    today_tokens: int
    week_tokens: int
    month_tokens: int
    all_tokens: int
    active_days_total: int
    current_streak: int
    longest_streak: int
    first_day: str
    heatmap_days: dict[str, int]
    session_titles: dict[tuple[str, str], str]


@dataclass(frozen=True)
class UsageSummary:
    """Aggregated PowerTools-grade telemetry view for a selected time window."""

    range_key: str
    total_tokens: int
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    reasoning_tokens: int
    cache_hit_rate: float
    requests: int
    sessions: int
    active_days: int
    avg_daily_tokens: int
    avg_elapsed_ms: float
    models: tuple[ModelUsageRow, ...]
    daily: tuple[DailyUsageRow, ...]
    trend_days: tuple[DailyUsageRow, ...]
    trend_is_hourly: bool
    projects: tuple[ProjectUsageRow, ...]
    top_sessions: tuple[SessionUsageRow, ...]
    success_requests: int = 0
    error_requests: int = 0
    priced_requests: int = 0
    total_cost_usd: float = 0.0
    heatmap_dates: tuple[str, ...] = ()
    heatmap_grid: tuple[tuple[tuple[int, int, float], ...], ...] = ()
    model_health: tuple[ModelHealthRow, ...] = ()
    timeout_requests: int = 0
    error_by_status: tuple[tuple[str, int], ...] = ()
    undated_tokens: int = 0


def format_tokens_compact(count: int) -> str:
    """Format large token counts concisely (e.g. 12.4K, 3.25M, 1.8B)."""
    n = max(0, int(count))
    if n >= 1_000_000_000:
        val = n / 1_000_000_000
        return f"{val:.2f}B" if val < 10 else f"{val:.1f}B"
    if n >= 1_000_000:
        val = n / 1_000_000
        return f"{val:.2f}M" if val < 10 else f"{val:.1f}M"
    if n >= 1_000:
        val = n / 1_000
        return f"{val:.1f}K" if val < 100 else f"{val:.0f}K"
    return str(n)


def format_tokens_exact(count: int) -> str:
    return f"{max(0, int(count)):,}"


@dataclass(frozen=True)
class ProviderTokenRow:
    """Aggregated token usage attributed to one configured provider entry."""

    name: str
    model: str
    total_tokens: int
    requests: int
    matched_providers: tuple[str, ...] = ()


def provider_token_totals(events: Iterable[UsageEvent]) -> dict[str, int]:
    """Total tokens per provider label as recorded in session usage telemetry."""
    totals: dict[str, int] = defaultdict(int)
    for ev in events:
        label = (ev.provider or "").strip()
        if not label:
            continue
        totals[label] += ev.total_tokens
    return dict(totals)


def provider_usage_rows(
    providers: Iterable[object],
    events: Iterable[UsageEvent],
) -> list[ProviderTokenRow]:
    """Combine configured providers with locally recorded token usage.

    Each configured provider is matched against telemetry labels by its display
    name, catalogue key (``provider``), protocol or model id (case-insensitive).
    Configured providers with no recorded usage still appear with zero tokens.
    """
    totals: dict[str, int] = defaultdict(int)
    requests: dict[str, int] = defaultdict(int)
    for ev in events:
        label = (ev.provider or "").strip()
        if label:
            requests[label] += ev.requests
            totals[label] += ev.total_tokens
    lowered: dict[str, list[str]] = defaultdict(list)
    for label in totals:
        lowered[label.casefold()].append(label)

    rows: list[ProviderTokenRow] = []
    claimed: set[str] = set()
    for cfg in providers:
        name = str(getattr(cfg, "display_name", "") or getattr(cfg, "name", "") or "").strip()
        model = str(getattr(cfg, "model", "") or "").strip()
        candidates = [
            name,
            str(getattr(cfg, "name", "") or "").strip(),
            str(getattr(cfg, "provider", "") or "").strip(),
            str(getattr(cfg, "protocol", "") or "").strip(),
            model,
        ]
        matched: list[str] = []
        for candidate in candidates:
            if not candidate:
                continue
            key = candidate.casefold()
            # Several spellings may share one normalized label. Attribute
            # each recorded spelling once, even across config aliases.
            for label in lowered.get(key, ()):
                if label not in claimed:
                    claimed.add(label)
                    matched.append(label)
        rows.append(
            ProviderTokenRow(
                name=name or model or "未命名提供商",
                model=model,
                total_tokens=sum(totals[label] for label in matched),
                requests=sum(requests.get(label, 0) for label in matched),
                matched_providers=tuple(matched),
            )
        )
    return rows


def format_cost_usd(amount: float | None) -> str:
    if amount is None:
        return "-"
    if amount >= 100:
        return f"${amount:.2f}"
    if amount >= 1:
        return f"${amount:.2f}"
    if amount >= 0.01:
        return f"${amount:.2f}"
    if amount > 0:
        return f"${amount:.3f}"
    return "$0.00"


def format_usage_summary_text(dataset: UsageDataset, summary: UsageSummary) -> str:
    """Build a crisp shareable plain-text summary of the selected usage range."""
    range_label = dict((k, t) for k, t, _ in RANGE_CHOICES).get(summary.range_key, summary.range_key)
    cost_part = f" · 估算费用 {format_cost_usd(summary.total_cost_usd)}" if summary.priced_requests > 0 else ""
    lines = [
        f"CodePulse 用量统计（{range_label}）",
        f"- 累计 Token：{format_tokens_exact(summary.total_tokens)}（{format_tokens_compact(summary.total_tokens)}）{cost_part}",
        f"- 构成：输入 {format_tokens_compact(summary.input_tokens + summary.cached_tokens)} · 输出 {format_tokens_compact(summary.output_tokens)} · 缓存命中 {summary.cache_hit_rate * 100:.1f}%",
        f"- 请求：{summary.requests} 次（{summary.success_requests} 成功 / {summary.error_requests} 错误）· {summary.sessions} 会话",
    ]
    if summary.undated_tokens:
        lines.append(f"- 含 {summary.undated_tokens:,} 个历史 Token 缺少明细，未计入分日统计和费用估算。")
    if summary.models:
        top = "、".join(f"{m.display_name} {m.share * 100:.1f}%" for m in summary.models[:3])
        lines.append(f"- 主力模型：{top}")
    return "\n".join(lines)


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


def _local_day_hour(ts: float) -> tuple[str, int]:
    try:
        dt = datetime.fromtimestamp(ts)
        return dt.strftime("%Y-%m-%d"), dt.hour
    except (OSError, OverflowError, ValueError):
        now = datetime.now()
        return now.strftime("%Y-%m-%d"), now.hour


def _read_session_title(session_dir: Path) -> str:
    """Best-effort lightweight session title lookup without reading full transcripts."""
    from codepulse.sessions_codec import _read_title_override

    try:
        title = _read_title_override(session_dir / "metadata.json")
        if title:
            return title
    except OSError:
        pass
    title_file = win_long_path(session_dir / "title.json")
    try:
        if title_file.is_file():
            data = json.loads(title_file.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(data, dict):
                t = str(data.get("title") or "").strip()
                if t:
                    return " ".join(t.split())
    except (OSError, ValueError):
        pass
    conv = win_long_path(session_dir / "conversation.jsonl")
    try:
        if conv.is_file():
            with conv.open("r", encoding="utf-8", errors="ignore") as fh:
                first = fh.readline(8192)
            if first:
                header = json.loads(first)
                if isinstance(header, dict):
                    t = str(header.get("title") or "").strip()
                    if t:
                        return " ".join(t.split())
    except (OSError, ValueError):
        pass
    return session_dir.name


def _session_model_hint(session_dir: Path) -> tuple[str, str, float]:
    """Read lightweight model/provider/timestamp fallback from session files."""
    model = ""
    provider = ""
    header_ts = 0.0
    mtime_ts = 0.0
    conv = win_long_path(session_dir / "conversation.jsonl")
    try:
        if conv.is_file():
            mtime_ts = max(mtime_ts, conv.stat().st_mtime)
            with conv.open("r", encoding="utf-8", errors="ignore") as fh:
                first = fh.readline(8192)
            if first:
                header = json.loads(first)
                if isinstance(header, dict):
                    model = str(header.get("model") or "")
                    provider = str(header.get("provider") or "")
                    header_ts = _safe_float(header.get("updated_at"))
    except (OSError, ValueError):
        pass
    usage_file = win_long_path(session_dir / USAGE_FILE_NAME)
    try:
        if usage_file.is_file():
            mtime_ts = max(mtime_ts, usage_file.stat().st_mtime)
    except OSError:
        pass
    return model, provider, header_ts or mtime_ts or time.time()


def _iter_session_dirs(project: Path, *, strict: bool = False) -> list[Path]:
    """Find session directories under <project>/.codepulse/sessions (desktop + legacy/tui)."""
    sessions_root = project / ".codepulse" / "sessions"
    if not win_long_path(sessions_root).is_dir():
        return []
    found: list[Path] = []
    seen: set[str] = set()
    for base in (sessions_root / "desktop", sessions_root):
        base_long = win_long_path(base)
        if not base_long.is_dir():
            continue
        try:
            with os.scandir(base_long) as entries:
                for entry in entries:
                    if not entry.is_dir() or entry.name in {"desktop", "tui"}:
                        continue
                    candidate = Path(entry.path)
                    key = str(candidate).casefold()
                    if key in seen:
                        continue
                    if any(win_long_path(candidate / name).is_file() for name in (LEDGER, *TRACES, USAGE_FILE_NAME)):
                        seen.add(key)
                        found.append(candidate)
        except OSError:
            if strict:
                raise
            continue
    return found


def _is_cancelled(cancelled: object) -> bool:
    if cancelled is None:
        return False
    is_set = getattr(cancelled, "is_set", None)
    if callable(is_set):
        return bool(is_set())
    if callable(cancelled):
        return bool(cancelled())
    return bool(cancelled)


def _stat_stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = win_long_path(path).stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return None


def _session_fingerprint(session_dir: Path) -> tuple[tuple[int, int] | None, ...]:
    return (
        *(_stat_stamp(session_dir / name) for name in (LEDGER, *TRACES)),
        _stat_stamp(session_dir / USAGE_FILE_NAME),
        _stat_stamp(session_dir / "conversation.jsonl"),
        _stat_stamp(session_dir / "title.json"),
        _stat_stamp(session_dir / "metadata.json"),
    )


def _scan_session(
    session_dir: Path,
    project_path: str,
    project_name: str,
    *,
    cancelled: object = None,
    strict: bool = False,
    scoped_id: str | None = None,
) -> list[UsageEvent] | None:
    session_id = scoped_id or session_dir.name
    events: list[UsageEvent] = []
    has_response = False
    recorded_input = recorded_output = 0
    seen: set[str] = set()
    for name in (*TRACES, LEDGER):
        req_path = win_long_path(session_dir / name)
        if not req_path.is_file():
            continue
        try:
            req_mtime = req_path.stat().st_mtime
        except OSError:
            req_mtime = 0.0
        try:
            with req_path.open("r", encoding="utf-8", errors="ignore") as fh:
                for line_idx, line in enumerate(fh):
                    if cancelled is not None and (line_idx & 0x1FF) == 0 and _is_cancelled(cancelled):
                        return None
                    if '"response"' not in line and '"request_error"' not in line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        if strict:
                            raise
                        continue
                    if not isinstance(rec, dict):
                        continue
                    ev_type = rec.get("event")
                    if ev_type not in ("request_error", "response"):
                        continue
                    record_id = event_identity(rec, line, line_idx)
                    if record_id in seen:
                        continue
                    seen.add(record_id)
                    if ev_type == "request_error":
                        ts = _safe_float(rec.get("time")) or req_mtime or time.time()
                        day_str, hour = _local_day_hour(ts)
                        model = str(rec.get("response_model") or rec.get("model") or "").strip() or "未知模型"
                        provider = str(rec.get("provider") or "").strip()
                        raw_status = rec.get("http_status")
                        http_status = (
                            int(raw_status)
                            if isinstance(raw_status, int) and not isinstance(raw_status, bool)
                            else None
                        )
                        events.append(
                            UsageEvent(
                                timestamp=ts,
                                day=day_str,
                                hour=hour,
                                project_path=project_path,
                                project_name=project_name,
                                session_id=session_id,
                                model=model,
                                provider=provider,
                                input_tokens=0,
                                output_tokens=0,
                                cached_tokens=0,
                                reasoning_tokens=0,
                                requests=1,
                                elapsed_ms=_safe_float(rec.get("elapsed_ms")),
                                is_error=True,
                                error_type=str(rec.get("error_type") or "error"),
                                cost_usd=None,
                                http_status=http_status,
                                error_code=str(rec.get("error_code") or ""),
                                is_timeout=bool(rec.get("is_timeout") is True),
                            )
                        )
                        continue
                    if ev_type != "response":
                        continue
                    available = rec.get("usage_available") is not False and any(
                        rec.get(field) is not None for field in ("input_tokens", "output_tokens", "cache_read", "cache_write")
                    )
                    raw_in = _safe_int(rec.get("input_tokens"))
                    out = _safe_int(rec.get("output_tokens"))
                    c_read = _safe_int(rec.get("cache_read"))
                    c_write = _safe_int(rec.get("cache_write"))
                    cached = c_read + c_write
                    reasoning = _safe_int(rec.get("reasoning_tokens"))
                    if rec.get("input_includes_cache") is True:
                        fresh_in = max(0, raw_in - cached)
                    else:
                        fresh_in = raw_in
                    if not available:
                        fresh_in = out = cached = reasoning = 0
                    else:
                        recorded_input += raw_in
                        recorded_output += out
                    has_response |= bool(fresh_in or out or cached)
                    ts = _safe_float(rec.get("time")) or req_mtime or time.time()
                    day_str, hour = _local_day_hour(ts)
                    model = str(rec.get("response_model") or rec.get("model") or "").strip() or "未知模型"
                    provider = str(rec.get("provider") or "").strip()
                    events.append(
                        UsageEvent(
                            timestamp=ts,
                            day=day_str,
                            hour=hour,
                            project_path=project_path,
                            project_name=project_name,
                            session_id=session_id,
                            model=model,
                            provider=provider,
                            input_tokens=fresh_in,
                            output_tokens=out,
                            cached_tokens=cached,
                            reasoning_tokens=reasoning,
                            requests=1,
                            elapsed_ms=_safe_float(rec.get("elapsed_ms")),
                            is_error=False,
                            cost_usd=estimate_event_cost_usd(model, fresh_in, out, cached, timestamp=ts) if available else None,
                        )
                    )
        except OSError:
            if strict:
                raise
    usage = read_usage(session_dir, strict=strict)
    if has_response:
        # A pre-ledger session may have lost older files. The surviving aggregate
        # cannot tell us which date, model, provider or price applied to the gap.
        missing_in, missing_out = missing_usage(usage, recorded_input, recorded_output)
        if missing_in or missing_out:
            events.append(UsageEvent(
                timestamp=0, day="", hour=0, project_path=project_path, project_name=project_name,
                session_id=session_id, model="历史用量（无明细）", provider="",
                input_tokens=missing_in, output_tokens=missing_out, cached_tokens=0,
                reasoning_tokens=0, requests=0,
            ))
        return events

    # For legacy sessions without any usage events preserve the original fallback.
    raw_in, out, c_read, c_write = usage
    cached = max(0, c_read) + max(0, c_write)
    out = max(0, out)
    model, provider, ts = _session_model_hint(session_dir)
    if provider.strip().lower() == "anthropic":
        fresh_in = max(0, raw_in)
    else:
        fresh_in = max(0, raw_in - cached) if raw_in >= cached else max(0, raw_in)
    if fresh_in == 0 and out == 0 and cached == 0:
        return events
    day_str, hour = _local_day_hour(ts)
    m_name = model or "未知模型"
    events.append(
        UsageEvent(
            timestamp=ts,
            day=day_str,
            hour=hour,
            project_path=project_path,
            project_name=project_name,
            session_id=session_id,
            model=m_name,
            provider=provider,
            input_tokens=fresh_in,
            output_tokens=out,
            cached_tokens=cached,
            reasoning_tokens=0,
            requests=0 if any(not ev.is_error for ev in events) else 1,
            elapsed_ms=0.0,
            is_error=False,
            cost_usd=estimate_event_cost_usd(m_name, fresh_in, out, cached, timestamp=ts),
        )
    )
    return events


def _compute_streaks(active_days: set[str], today: date) -> tuple[int, int]:
    """Return (current_streak_days, longest_streak_days) from ISO date strings."""
    if not active_days:
        return 0, 0
    parsed = sorted(date.fromisoformat(d) for d in active_days)
    longest = 1
    run = 1
    for prev, cur in zip(parsed, parsed[1:]):
        if (cur - prev).days == 1:
            run += 1
            if run > longest:
                longest = run
        else:
            run = 1
    cur_streak = 0
    cursor = today if today.isoformat() in active_days else (today - timedelta(days=1))
    while cursor.isoformat() in active_days:
        cur_streak += 1
        cursor -= timedelta(days=1)
    return cur_streak, longest


@dataclass(frozen=True)
class UsageScanResult:
    """Result of a fingerprint-aware / incremental usage scan."""

    dataset: UsageDataset
    fingerprint: tuple[object, ...]
    session_cache: dict[
        tuple[str, str],
        tuple[tuple[str, tuple[tuple[int, int] | None, ...]], tuple[UsageEvent, ...], str],
    ]
    changed: bool


def _build_dataset(
    events: list[UsageEvent],
    session_titles: dict[tuple[str, str], str],
    now_ts: float,
    today: date,
) -> UsageDataset:
    today_str = today.isoformat()
    week_cutoff = (today - timedelta(days=6)).isoformat()
    month_cutoff = (today - timedelta(days=29)).isoformat()

    today_tok = week_tok = month_tok = all_tok = 0
    heatmap: dict[str, int] = defaultdict(int)
    for ev in events:
        if ev.is_error:
            continue
        tot = ev.total_tokens
        all_tok += tot
        if not ev.day:
            continue
        heatmap[ev.day] += tot
        if ev.day == today_str:
            today_tok += tot
        if week_cutoff <= ev.day <= today_str:
            week_tok += tot
        if month_cutoff <= ev.day <= today_str:
            month_tok += tot

    active_day_keys = {d for d, v in heatmap.items() if v > 0}
    first_day = min(active_day_keys) if active_day_keys else ""
    cur_streak, longest_streak = _compute_streaks(active_day_keys, today)

    return UsageDataset(
        events=tuple(events),
        scanned_at=now_ts,
        today_tokens=today_tok,
        week_tokens=week_tok,
        month_tokens=month_tok,
        all_tokens=all_tok,
        active_days_total=len(active_day_keys),
        current_streak=cur_streak,
        longest_streak=longest_streak,
        first_day=first_day,
        heatmap_days=dict(heatmap),
        session_titles=session_titles,
    )


def scan_usage_dataset(
    projects: Iterable[tuple[Path, str]],
    *,
    cached_dataset: UsageDataset | None = None,
    cached_fingerprint: tuple[object, ...] | None = None,
    session_cache: dict[
        tuple[str, str],
        tuple[tuple[str, tuple[tuple[int, int] | None, ...]], tuple[UsageEvent, ...], str],
    ] | None = None,
    now: float | None = None,
    cancelled: object = None,
    strict: bool = False,
) -> UsageScanResult | None:
    """Scan supplied workspaces with (mtime_ns, size) fingerprinting and per-session reuse."""
    if _is_cancelled(cancelled):
        return None
    now_ts = time.time() if now is None else float(now)
    today = datetime.fromtimestamp(now_ts).date()
    today_str = today.isoformat()

    seen_projects: set[str] = set()
    discovered: list[tuple[str, str, Path, str, tuple[str, tuple[tuple[int, int] | None, ...]]]] = []
    fp_entries: list[tuple[str, str, tuple[tuple[str, tuple[tuple[int, int] | None, ...]], ...]]] = []

    for raw_path, display_name in projects:
        if _is_cancelled(cancelled):
            return None
        path = Path(raw_path)
        key = str(path).casefold()
        if key in seen_projects:
            continue
        seen_projects.add(key)
        p_str = str(path)
        p_name = display_name or path.name or p_str
        if strict and not win_long_path(path).is_dir():
            raise FileNotFoundError(path)
        s_dirs = sorted(_iter_session_dirs(path, strict=strict), key=lambda d: str(d).casefold())
        sess_fps: list[tuple[str, tuple[tuple[int, int] | None, ...]]] = []
        desktop_ids = {d.name for d in s_dirs if d.parent.name == "desktop"}
        for session_dir in s_dirs:
            if _is_cancelled(cancelled):
                return None
            stamp = _session_fingerprint(session_dir)
            # Desktop and terminal use independent ID spaces. Preserve normal
            # display IDs and disambiguate only actual collisions.
            sid = session_dir.name
            client = "desktop" if session_dir.parent.name == "desktop" else "terminal"
            if client == "terminal" and sid in desktop_ids:
                sid = "terminal/" + sid
            sess_fps.append((client + "/" + sid, stamp))
            discovered.append((p_str, p_name, session_dir, sid, (p_name, stamp)))
        fp_entries.append((p_str, p_name, tuple(sess_fps)))

    fingerprint: tuple[object, ...] = (today_str, tuple(fp_entries))
    if cached_dataset is not None and cached_fingerprint == fingerprint:
        return UsageScanResult(
            dataset=cached_dataset,
            fingerprint=fingerprint,
            session_cache=dict(session_cache or {}),
            changed=False,
        )

    prior_cache = session_cache or {}
    new_cache: dict[
        tuple[str, str],
        tuple[tuple[str, tuple[tuple[int, int] | None, ...]], tuple[UsageEvent, ...], str],
    ] = {}
    events: list[UsageEvent] = []
    session_titles: dict[tuple[str, str], str] = {}

    for p_str, p_name, session_dir, sid, sess_key_stamp in discovered:
        if _is_cancelled(cancelled):
            return None
        s_key = (p_str, sid)
        cache_key = (str(session_dir), sid)
        cached_entry = prior_cache.get(cache_key)
        if cached_entry is not None and cached_entry[0] == sess_key_stamp:
            _, cached_evs, cached_title = cached_entry
            if cached_evs:
                events.extend(cached_evs)
                session_titles[s_key] = cached_title
            new_cache[cache_key] = cached_entry
            continue
        scanned = _scan_session(session_dir, p_str, p_name, cancelled=cancelled, strict=strict, scoped_id=sid)
        if scanned is None:
            return None
        evs_tuple = tuple(scanned)
        title = _read_session_title(session_dir) if evs_tuple else session_dir.name
        if evs_tuple:
            events.extend(evs_tuple)
            session_titles[s_key] = title
        new_cache[cache_key] = (sess_key_stamp, evs_tuple, title)

    dataset = _build_dataset(events, session_titles, now_ts, today)
    return UsageScanResult(
        dataset=dataset,
        fingerprint=fingerprint,
        session_cache=new_cache,
        changed=True,
    )


def collect_usage_dataset(
    projects: Iterable[tuple[Path, str]],
    *,
    now: float | None = None,
    strict: bool = False,
) -> UsageDataset:
    """Scan all supplied (project_path, display_name) workspaces for local token usage."""
    result = scan_usage_dataset(projects, now=now, strict=strict)
    assert result is not None
    return result.dataset


def summarize_usage(
    dataset: UsageDataset,
    range_key: str = "all",
    *,
    now: float | None = None,
    start_ts: float | None = None,
    end_ts: float | None = None,
    project_filter: str | None = None,
    model_filter: str | None = None,
) -> UsageSummary:
    """Aggregate a scanned UsageDataset for PowerTools ranges & custom intervals."""
    now_ts = dataset.scanned_at if now is None else float(now)
    today = datetime.fromtimestamp(now_ts).date()
    today_key = today.isoformat()
    days_map = {key: days for key, _label, days in RANGE_CHOICES}
    days_map.setdefault("week", 7)
    days_map.setdefault("month", 30)
    span = days_map.get(range_key, None)

    custom_mode = range_key == "custom" and start_ts is not None and end_ts is not None
    hourly_window_mode = False
    trend_day = today
    if custom_mode:
        lo_ts = min(float(start_ts), float(end_ts))
        hi_ts = max(float(start_ts), float(end_ts))
        if hi_ts > lo_ts:
            filtered = [ev for ev in dataset.events if lo_ts <= ev.timestamp < hi_ts]
        else:
            filtered = [ev for ev in dataset.events if ev.timestamp == lo_ts]
        custom_span_hours = max(1, int(math.ceil((hi_ts - lo_ts) / 3600.0)))
        trend_is_hourly = custom_span_hours <= 48
        hourly_window_mode = trend_is_hourly
        eff_hi = max(lo_ts, hi_ts - 1.0) if hi_ts > lo_ts else hi_ts
        anchor_end_date = datetime.fromtimestamp(eff_hi).date()
    elif range_key == "last_24h":
        lo_ts = now_ts - 86400.0
        hi_ts = now_ts
        filtered = [ev for ev in dataset.events if lo_ts <= ev.timestamp <= hi_ts]
        trend_is_hourly = True
        hourly_window_mode = True
        anchor_end_date = today
    elif range_key == "yesterday":
        lo_ts = hi_ts = 0.0
        yday = today - timedelta(days=1)
        yday_iso = yday.isoformat()
        filtered = [ev for ev in dataset.events if ev.day == yday_iso]
        trend_is_hourly = True
        trend_day = yday
        anchor_end_date = yday
    elif range_key in {"this_week", "this_month"}:
        first = today - timedelta(days=today.weekday()) if range_key == "this_week" else today.replace(day=1)
        lo_ts = hi_ts = 0.0
        cutoff_day = first.isoformat()
        filtered = [ev for ev in dataset.events if cutoff_day <= ev.day <= today_key]
        trend_is_hourly = False
        anchor_end_date = today
    else:
        lo_ts = hi_ts = 0.0
        cutoff_day = (today - timedelta(days=span - 1)).isoformat() if span is not None else ""
        filtered = [ev for ev in dataset.events if not cutoff_day or cutoff_day <= ev.day <= today_key]
        trend_is_hourly = range_key == "day"
        anchor_end_date = today

    if range_key != "all":
        filtered = [ev for ev in filtered if ev.day]
    if project_filter:
        filtered = [ev for ev in filtered if ev.project_path == project_filter]
    if model_filter:
        filtered = [
            ev
            for ev in filtered
            if (ev.model.rsplit("/", 1)[-1] if "/" in ev.model else ev.model) == model_filter
            or ev.model == model_filter
        ]

    # 29-day window for the PowerTools heatmap, model health timeline, and project strips
    hm_start = anchor_end_date - timedelta(days=HEATMAP_DAYS - 1)
    hm_dates = tuple((hm_start + timedelta(days=i)).isoformat() for i in range(HEATMAP_DAYS))
    hm_index = {d: i for i, d in enumerate(hm_dates)}
    # 7 rows (24h time-of-day blocks) x 29 cols -> [tokens, requests, cost]
    hm_cells = [[[0, 0, 0.0] for _ in range(HEATMAP_DAYS)] for _ in range(HEATMAP_SLOTS)]

    total_in = total_out = total_cached = total_reasoning = 0
    total_reqs = success_reqs = error_reqs = priced_reqs = 0
    total_cost = 0.0
    elapsed_sum = 0.0
    elapsed_count = 0
    sessions_all: set[tuple[str, str]] = set()

    # by_model[model_id] = [in, out, cached, reasoning, reqs, cost_sum, priced_cnt,
    #                       elapsed_sum, elapsed_cnt, speed_out_sum, speed_sec_sum, peak_tps, err_reqs, sessions_set]
    by_model: dict[str, list] = defaultdict(lambda: [0, 0, 0, 0, 0, 0.0, 0, 0.0, 0, 0, 0.0, 0.0, 0, set()])
    # by_model_health[model_id] = [[ok, err] for 29 days]
    by_model_health: dict[str, list[list[int]]] = {}
    by_model_timeouts: dict[str, int] = defaultdict(int)
    by_model_status: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    by_error_status: dict[str, int] = defaultdict(int)
    timeout_reqs = 0
    by_day: dict[str, list] = {}
    by_day_models: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    by_hour: dict[str, list] = {}
    by_hour_models: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    by_project: dict[str, list] = {}
    by_project_daily: dict[str, list[list]] = {}
    by_session: dict[tuple[str, str], list] = {}

    for ev in filtered:
        skey = (ev.project_path, ev.session_id)
        sessions_all.add(skey)
        disp_model = ev.model.rsplit("/", 1)[-1] if "/" in ev.model else ev.model
        total_reqs += ev.requests

        mh = by_model_health.get(ev.model)
        if mh is None:
            mh = [[0, 0] for _ in range(HEATMAP_DAYS)]
            by_model_health[ev.model] = mh

        day_idx = hm_index.get(ev.day)
        slot_idx = max(0, min(HEATMAP_SLOTS - 1, (ev.hour * HEATMAP_SLOTS) // 24))

        m = by_model[ev.model]
        m[4] += ev.requests
        m[13].add(skey)

        d = by_day.get(ev.day)
        if d is None:
            d = [0, 0, 0, 0, 0, set(), 0.0]
            by_day[ev.day] = d
        d[4] += ev.requests
        d[5].add(skey)

        if trend_is_hourly:
            h_key = f"{ev.day} {ev.hour:02d}:00" if hourly_window_mode else f"{ev.hour:02d}:00"
            h = by_hour.get(h_key)
            if h is None:
                h = [0, 0, 0, 0, 0, set(), 0.0]
                by_hour[h_key] = h
            h[4] += ev.requests
            h[5].add(skey)
        else:
            h_key = ""
            h = None

        p = by_project.get(ev.project_path)
        if p is None:
            p = [ev.project_name, 0, 0, 0, 0, 0, set(), set(), 0.0]
            by_project[ev.project_path] = p
            by_project_daily[ev.project_path] = [[0, 0, 0.0] for _ in range(HEATMAP_DAYS)]
        p[5] += ev.requests
        p[6].add(skey)
        p[7].add(disp_model)
        if day_idx is not None:
            pd = by_project_daily[ev.project_path][day_idx]
            pd[1] += ev.requests
        else:
            pd = None

        s = by_session.get(skey)
        if s is None:
            s = [ev.project_name, ev.model, 0, 0, 0, 0, ev.timestamp]
            by_session[skey] = s
        if ev.day:
            s[1] = ev.model
        s[5] += ev.requests
        if ev.timestamp > s[6]:
            s[6] = ev.timestamp

        if ev.is_error:
            error_reqs += ev.requests
            m[12] += ev.requests
            if ev.is_timeout:
                timeout_reqs += ev.requests
                by_model_timeouts[ev.model] += ev.requests
            if ev.http_status is not None:
                status_key = str(ev.http_status)
                by_error_status[status_key] += ev.requests
                by_model_status[ev.model][status_key] += ev.requests
            if day_idx is not None:
                mh[day_idx][1] += ev.requests
                hm_cells[slot_idx][day_idx][1] += ev.requests
            continue

        success_reqs += ev.requests
        if day_idx is not None:
            mh[day_idx][0] += ev.requests

        total_in += ev.input_tokens
        total_out += ev.output_tokens
        total_cached += ev.cached_tokens
        total_reasoning += ev.reasoning_tokens
        ev_cost = ev.cost_usd
        if ev_cost is not None:
            priced_reqs += ev.requests
            total_cost += ev_cost
            m[5] += ev_cost
            m[6] += ev.requests

        if ev.elapsed_ms > 0:
            elapsed_sum += ev.elapsed_ms
            elapsed_count += 1
            m[7] += ev.elapsed_ms
            m[8] += 1
            if ev.output_tokens > 0 and ev.elapsed_ms >= 50.0:
                sec = ev.elapsed_ms / 1000.0
                m[9] += ev.output_tokens
                m[10] += sec
                tps = ev.output_tokens / sec
                if tps > m[11]:
                    m[11] = tps

        m[0] += ev.input_tokens
        m[1] += ev.output_tokens
        m[2] += ev.cached_tokens
        m[3] += ev.reasoning_tokens

        if day_idx is not None:
            cell = hm_cells[slot_idx][day_idx]
            cell[0] += ev.total_tokens
            cell[1] += ev.requests
            if ev_cost is not None:
                cell[2] += ev_cost

        d[0] += ev.input_tokens
        d[1] += ev.output_tokens
        d[2] += ev.cached_tokens
        d[3] += ev.reasoning_tokens
        if ev_cost is not None:
            d[6] += ev_cost
        by_day_models[ev.day][disp_model] += ev.total_tokens

        if h is not None:
            h[0] += ev.input_tokens
            h[1] += ev.output_tokens
            h[2] += ev.cached_tokens
            h[3] += ev.reasoning_tokens
            if ev_cost is not None:
                h[6] += ev_cost
            by_hour_models[h_key][disp_model] += ev.total_tokens

        p[1] += ev.input_tokens
        p[2] += ev.output_tokens
        p[3] += ev.cached_tokens
        p[4] += ev.reasoning_tokens
        if ev_cost is not None:
            p[8] += ev_cost
        if pd is not None:
            pd[0] += ev.total_tokens
            if ev_cost is not None:
                pd[2] += ev_cost

        s[2] += ev.input_tokens
        s[3] += ev.output_tokens
        s[4] += ev.cached_tokens

    total_tokens = total_in + total_out + total_cached
    # Cache usage is unknowable for missing records. Exclude their inputs from the ratio.
    undated = by_day.pop("", None)
    undated_tokens = undated[0] + undated[1] if undated else 0
    input_pool = total_in + total_cached - (undated[0] if undated else 0)
    cache_hit_rate = (total_cached / input_pool) if input_pool > 0 else 0.0

    model_rows: list[ModelUsageRow] = []
    for model_id, vals in by_model.items():
        m_total = vals[0] + vals[1] + vals[2]
        m_in_pool = vals[0] + vals[2]
        m_hit = (vals[2] / m_in_pool) if m_in_pool > 0 else 0.0
        m_avg_ms = (vals[7] / vals[8]) if vals[8] > 0 else 0.0
        m_avg_tps = (vals[9] / vals[10]) if vals[10] > 0 else 0.0
        model_rows.append(
            ModelUsageRow(
                model=model_id,
                display_name=model_id.rsplit("/", 1)[-1] if "/" in model_id else model_id,
                total_tokens=m_total,
                input_tokens=vals[0],
                output_tokens=vals[1],
                cached_tokens=vals[2],
                reasoning_tokens=vals[3],
                requests=vals[4],
                share=(m_total / total_tokens) if total_tokens > 0 else 0.0,
                cost_usd=(vals[5] if vals[6] > 0 else None),
                priced_requests=vals[6],
                avg_elapsed_ms=m_avg_ms,
                avg_tok_per_sec=m_avg_tps,
                peak_tok_per_sec=vals[11],
                cache_hit_rate=m_hit,
                error_requests=vals[12],
                sessions=len(vals[13]),
                timeout_requests=by_model_timeouts.get(model_id, 0),
                error_by_status=tuple(sorted(by_model_status.get(model_id, {}).items())),
            )
        )
    model_rows.sort(key=lambda r: (-r.total_tokens, -r.requests, r.display_name))

    health_rows: list[ModelHealthRow] = []
    for m_row in model_rows[:8]:
        buckets = by_model_health.get(m_row.model)
        if not buckets or not m_row.requests:
            continue
        req_tot = m_row.requests
        ok_total = max(0, m_row.requests - m_row.error_requests)
        rate = (ok_total / req_tot) if req_tot > 0 else 1.0
        day_tuples = tuple((hm_dates[i], buckets[i][0], buckets[i][1]) for i in range(HEATMAP_DAYS))
        health_rows.append(
            ModelHealthRow(
                model=m_row.model,
                display_name=m_row.display_name,
                days=day_tuples,
                success_rate=rate,
                total_requests=m_row.requests,
            )
        )

    def _sorted_breakdown(mapping: dict[str, int] | None) -> tuple[tuple[str, int], ...]:
        if not mapping:
            return ()
        return tuple(sorted(mapping.items(), key=lambda kv: (-kv[1], kv[0])))

    def _cn_day(d_obj: date) -> str:
        return f"{d_obj.year}年{d_obj.month}月{d_obj.day}日"

    daily_rows: list[DailyUsageRow] = []
    for day_str, vals in sorted(by_day.items(), reverse=True):
        d_total = vals[0] + vals[1] + vals[2]
        daily_rows.append(
            DailyUsageRow(
                day=day_str,
                total_tokens=d_total,
                input_tokens=vals[0],
                output_tokens=vals[1],
                cached_tokens=vals[2],
                reasoning_tokens=vals[3],
                requests=vals[4],
                sessions=len(vals[5]),
                model_breakdown=_sorted_breakdown(by_day_models.get(day_str)),
                title=_cn_day(date.fromisoformat(day_str)),
                cost_usd=vals[6],
            )
        )

    trend_rows: list[DailyUsageRow] = []
    if trend_is_hourly:
        if hourly_window_mode:
            eff_hi = max(lo_ts, hi_ts - 1.0) if (custom_mode and hi_ts > lo_ts) else hi_ts
            start_dt = datetime.fromtimestamp(lo_ts).replace(minute=0, second=0, microsecond=0)
            end_dt = datetime.fromtimestamp(eff_hi).replace(minute=0, second=0, microsecond=0)
            cursor = start_dt
            while cursor <= end_dt and len(trend_rows) < 49:
                h_key = cursor.strftime("%Y-%m-%d %H:00")
                label = cursor.strftime("%m-%d %H:00") if start_dt.date() != end_dt.date() else cursor.strftime("%H:00")
                h_title = f"{_cn_day(cursor.date())} {cursor.strftime('%H:00')}"
                vals = by_hour.get(h_key)
                if vals is None:
                    trend_rows.append(DailyUsageRow(label, 0, 0, 0, 0, 0, 0, 0, (), h_title, 0.0))
                else:
                    trend_rows.append(
                        DailyUsageRow(
                            day=label,
                            total_tokens=vals[0] + vals[1] + vals[2],
                            input_tokens=vals[0],
                            output_tokens=vals[1],
                            cached_tokens=vals[2],
                            reasoning_tokens=vals[3],
                            requests=vals[4],
                            sessions=len(vals[5]),
                            model_breakdown=_sorted_breakdown(by_hour_models.get(h_key)),
                            title=h_title,
                            cost_usd=vals[6],
                        )
                    )
                cursor += timedelta(hours=1)
        else:
            for hr in range(24):
                label = f"{hr:02d}:00"
                h_title = f"{_cn_day(trend_day)} {label}"
                vals = by_hour.get(label)
                if vals is None:
                    trend_rows.append(DailyUsageRow(label, 0, 0, 0, 0, 0, 0, 0, (), h_title, 0.0))
                else:
                    trend_rows.append(
                        DailyUsageRow(
                            day=label,
                            total_tokens=vals[0] + vals[1] + vals[2],
                            input_tokens=vals[0],
                            output_tokens=vals[1],
                            cached_tokens=vals[2],
                            reasoning_tokens=vals[3],
                            requests=vals[4],
                            sessions=len(vals[5]),
                            model_breakdown=_sorted_breakdown(by_hour_models.get(label)),
                            title=h_title,
                            cost_usd=vals[6],
                        )
                    )
    else:
        if custom_mode:
            eff_hi = max(lo_ts, hi_ts - 1.0) if hi_ts > lo_ts else hi_ts
            start_date = datetime.fromtimestamp(lo_ts).date()
            end_date = datetime.fromtimestamp(eff_hi).date()
            chart_days = min(31, max(7, (end_date - start_date).days + 1))
            start_date = end_date - timedelta(days=chart_days - 1)
        elif span is not None:
            # The activity heatmap has 29 columns, but a 30-day or calendar
            # month trend must include every day represented in its totals.
            chart_days = max(7, today.day if range_key == "this_month" else span)
            start_date = today - timedelta(days=chart_days - 1)
        else:
            chart_days = 29
            start_date = today - timedelta(days=chart_days - 1)

        for offset in range(chart_days):
            cur_date = start_date + timedelta(days=offset)
            day_str = cur_date.isoformat()
            d_title = _cn_day(cur_date)
            vals = by_day.get(day_str)
            if vals is None:
                trend_rows.append(DailyUsageRow(day_str, 0, 0, 0, 0, 0, 0, 0, (), d_title, 0.0))
            else:
                trend_rows.append(
                    DailyUsageRow(
                        day=day_str,
                        total_tokens=vals[0] + vals[1] + vals[2],
                        input_tokens=vals[0],
                        output_tokens=vals[1],
                        cached_tokens=vals[2],
                        reasoning_tokens=vals[3],
                        requests=vals[4],
                        sessions=len(vals[5]),
                        model_breakdown=_sorted_breakdown(by_day_models.get(day_str)),
                        title=d_title,
                        cost_usd=vals[6],
                    )
                )

    project_rows: list[ProjectUsageRow] = []
    for proj_path, vals in by_project.items():
        p_total = vals[1] + vals[2] + vals[3]
        p_daily = by_project_daily.get(proj_path, [[0, 0, 0.0] for _ in range(HEATMAP_DAYS)])
        project_rows.append(
            ProjectUsageRow(
                project_path=proj_path,
                project_name=vals[0],
                total_tokens=p_total,
                input_tokens=vals[1],
                output_tokens=vals[2],
                cached_tokens=vals[3],
                reasoning_tokens=vals[4],
                requests=vals[5],
                sessions=len(vals[6]),
                share=(p_total / total_tokens) if total_tokens > 0 else 0.0,
                model_count=len(vals[7]),
                cost_usd=vals[8],
                daily_tokens=tuple(int(x[0]) for x in p_daily),
                daily_requests=tuple(int(x[1]) for x in p_daily),
                daily_cost=tuple(float(x[2]) for x in p_daily),
            )
        )
    project_rows.sort(key=lambda r: (-r.total_tokens, r.project_name))

    session_rows: list[SessionUsageRow] = []
    for skey, vals in by_session.items():
        proj_path, sid = skey
        s_total = vals[2] + vals[3] + vals[4]
        raw_model = str(vals[1])
        session_rows.append(
            SessionUsageRow(
                project_path=proj_path,
                project_name=vals[0],
                session_id=sid,
                title=dataset.session_titles.get(skey, sid),
                model=raw_model.rsplit("/", 1)[-1] if "/" in raw_model else raw_model,
                total_tokens=s_total,
                input_tokens=vals[2],
                output_tokens=vals[3],
                cached_tokens=vals[4],
                requests=vals[5],
                updated_at=vals[6],
            )
        )
    session_rows.sort(key=lambda r: (-r.total_tokens, -r.updated_at))

    # Error-only and zero-usage dates still contribute to request health, not token averages.
    active_days = sum(row.total_tokens > 0 for row in daily_rows)
    avg_daily = int(round((total_tokens - undated_tokens) / active_days)) if active_days > 0 else 0
    avg_elapsed = (elapsed_sum / elapsed_count) if elapsed_count > 0 else 0.0
    hm_grid_tuple = tuple(
        tuple((int(c[0]), int(c[1]), float(c[2])) for c in row)
        for row in hm_cells
    )

    return UsageSummary(
        range_key=range_key,
        total_tokens=total_tokens,
        input_tokens=total_in,
        output_tokens=total_out,
        cached_tokens=total_cached,
        reasoning_tokens=total_reasoning,
        cache_hit_rate=cache_hit_rate,
        requests=total_reqs,
        sessions=len(sessions_all),
        active_days=active_days,
        avg_daily_tokens=avg_daily,
        undated_tokens=undated_tokens,
        avg_elapsed_ms=avg_elapsed,
        models=tuple(model_rows),
        daily=tuple(daily_rows),
        trend_days=tuple(trend_rows),
        trend_is_hourly=trend_is_hourly,
        projects=tuple(project_rows),
        top_sessions=tuple(session_rows),
        success_requests=success_reqs,
        error_requests=error_reqs,
        priced_requests=priced_reqs,
        total_cost_usd=total_cost,
        heatmap_dates=hm_dates,
        heatmap_grid=hm_grid_tuple,
        model_health=tuple(health_rows),
        timeout_requests=timeout_reqs,
        error_by_status=tuple(sorted(by_error_status.items())),
    )


_SNAPSHOT_VERSION = 3


def _event_to_row(ev: UsageEvent) -> list[object]:
    return [
        ev.timestamp,
        ev.day,
        ev.hour,
        ev.project_path,
        ev.project_name,
        ev.session_id,
        ev.model,
        ev.provider,
        ev.input_tokens,
        ev.output_tokens,
        ev.cached_tokens,
        ev.reasoning_tokens,
        ev.requests,
        ev.elapsed_ms,
        1 if ev.is_error else 0,
        ev.error_type,
        ev.cost_usd,
        ev.http_status,
        ev.error_code,
        1 if ev.is_timeout else 0,
    ]


def _event_from_row(row: object) -> UsageEvent | None:
    if not isinstance(row, list) or len(row) not in (17, 20):
        return None
    try:
        raw_cost = row[16]
        cost = None if raw_cost is None else float(raw_cost)
        http_status = int(row[17]) if len(row) == 20 and row[17] is not None else None
        error_code = str(row[18]) if len(row) == 20 and row[18] is not None else ""
        is_timeout = bool(row[19]) if len(row) == 20 else False
        return UsageEvent(
            timestamp=float(row[0]),
            day=str(row[1]),
            hour=int(row[2]),
            project_path=str(row[3]),
            project_name=str(row[4]),
            session_id=str(row[5]),
            model=str(row[6]),
            provider=str(row[7]),
            input_tokens=int(row[8]),
            output_tokens=int(row[9]),
            cached_tokens=int(row[10]),
            reasoning_tokens=int(row[11]),
            requests=int(row[12]),
            elapsed_ms=float(row[13]),
            is_error=bool(row[14]),
            error_type=str(row[15]),
            cost_usd=cost,
            http_status=http_status,
            error_code=error_code,
            is_timeout=is_timeout,
        )
    except (TypeError, ValueError):
        return None


def save_usage_snapshot(path: Path | str, dataset: UsageDataset) -> None:
    """Persist a compact local UsageDataset snapshot for instant first-click display."""
    target = Path(path)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    payload = {
        "v": _SNAPSHOT_VERSION,
        "scanned_at": dataset.scanned_at,
        "events": [_event_to_row(ev) for ev in dataset.events],
        "titles": [[p, sid, title] for (p, sid), title in dataset.session_titles.items()],
    }
    try:
        win_long_path(target.parent).mkdir(parents=True, exist_ok=True)
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        win_long_path(tmp).write_text(raw, encoding="utf-8")
        os.replace(win_long_path(tmp), win_long_path(target))
    except (OSError, TypeError, ValueError):
        try:
            win_long_path(tmp).unlink(missing_ok=True)
        except OSError:
            pass


def load_usage_snapshot(
    path: Path | str,
    *,
    allowed_projects: Iterable[str | Path] | None = None,
    now: float | None = None,
) -> UsageDataset | None:
    """Load a persisted UsageDataset snapshot, returning None if missing or invalid."""
    target = win_long_path(Path(path))
    try:
        if not target.is_file():
            return None
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("v") != _SNAPSHOT_VERSION:
        return None
    raw_events = payload.get("events")
    if not isinstance(raw_events, list):
        return None
    allowed: set[str] | None = None
    if allowed_projects is not None:
        allowed = {str(Path(p)).casefold() for p in allowed_projects}
    events: list[UsageEvent] = []
    for row in raw_events:
        ev = _event_from_row(row)
        if ev is None:
            continue
        if allowed is not None and ev.project_path.casefold() not in allowed:
            continue
        events.append(ev)
    if not events:
        return None
    session_titles: dict[tuple[str, str], str] = {}
    raw_titles = payload.get("titles")
    if isinstance(raw_titles, list):
        for entry in raw_titles:
            if isinstance(entry, list) and len(entry) == 3:
                p_str, sid, title = str(entry[0]), str(entry[1]), str(entry[2])
                if allowed is None or p_str.casefold() in allowed:
                    session_titles[(p_str, sid)] = title
    scanned_at = _safe_float(payload.get("scanned_at")) or time.time()
    ref_ts = scanned_at if now is None else float(now)
    today = datetime.fromtimestamp(ref_ts).date()
    return _build_dataset(events, session_titles, scanned_at, today)
