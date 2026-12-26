"""Wire-fidelity transparent HTTP metering proxy for containerized benchmark runs.

Why a pass-through proxy instead of protocol-translating bridges:
1. Secrets stay strictly on the host (containers only see a per-run dummy token).
2. CodePulse's ``OpenAICompatProvider`` requests and SSE streams reach DeepSeek
   byte-for-byte unmodified, preserving ``reasoning_content`` multi-turn
   round-tripping, ``cache_guided_instructions``, and exact tool schemas.
3. Every request is attributed via URL prefix ``/s/<run_tag>/v1/...`` and logged
   with TTFT, headers latency, total duration, HTTP status, token usage, cached
   tokens, reasoning presence, and tool calls emitted.
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass, field
import json
from pathlib import Path
import secrets
import time
from typing import Any
from urllib.parse import quote, unquote

from aiohttp import web
import httpx


_HOP_BY_HOP = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "accept-encoding",
})


@dataclass
class RequestMetric:
    run_tag: str
    request_index: int
    started_at: float
    path: str
    model: str = ""
    stream: bool = False
    request_bytes: int = 0
    message_count: int = 0
    tool_count: int = 0
    reasoning_messages_sent: int = 0
    http_status: int = 0
    headers_ms: float | None = None
    ttft_ms: float | None = None
    total_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cache_creation_tokens: int = 0
    reasoning_tokens: int = 0
    usage_reported: bool = False
    reasoning_chars: int = 0
    content_chars: int = 0
    tool_calls_emitted: list[str] = field(default_factory=list)
    finish_reason: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_tag": self.run_tag,
            "request_index": self.request_index,
            "started_at": round(self.started_at, 3),
            "path": self.path,
            "model": self.model,
            "stream": self.stream,
            "request_bytes": self.request_bytes,
            "message_count": self.message_count,
            "tool_count": self.tool_count,
            "reasoning_messages_sent": self.reasoning_messages_sent,
            "http_status": self.http_status,
            "headers_ms": round(self.headers_ms, 2) if self.headers_ms is not None else None,
            "ttft_ms": round(self.ttft_ms, 2) if self.ttft_ms is not None else None,
            "total_ms": round(self.total_ms, 2),
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_tokens": self.cached_tokens,
            "cache_creation_tokens": self.cache_creation_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "usage_reported": self.usage_reported,
            "reasoning_chars": self.reasoning_chars,
            "content_chars": self.content_chars,
            "tool_calls_emitted": self.tool_calls_emitted,
            "finish_reason": self.finish_reason,
            "error": self.error,
        }


def _extract_usage(metric: RequestMetric, usage: dict[str, Any]) -> None:
    if not isinstance(usage, dict):
        return
    metric.usage_reported = True
    prompt = usage.get("prompt_tokens")
    if prompt is None:
        prompt = usage.get("input_tokens")
    comp = usage.get("completion_tokens")
    if comp is None:
        comp = usage.get("output_tokens")
    if isinstance(prompt, int):
        metric.input_tokens = prompt
    if isinstance(comp, int):
        metric.output_tokens = comp

    p_details = usage.get("prompt_tokens_details")
    if isinstance(p_details, dict):
        cached = p_details.get("cached_tokens")
        if isinstance(cached, int):
            metric.cached_tokens = cached
        created = p_details.get("cache_creation_input_tokens")
        if isinstance(created, int):
            metric.cache_creation_tokens = created
    if not metric.cached_tokens and isinstance(usage.get("prompt_cache_hit_tokens"), int):
        metric.cached_tokens = int(usage["prompt_cache_hit_tokens"])

    c_details = usage.get("completion_tokens_details")
    if isinstance(c_details, dict):
        rt = c_details.get("reasoning_tokens")
        if isinstance(rt, int):
            metric.reasoning_tokens = rt


class WireMeteringProxy:
    """Host-side HTTP pass-through proxy with per-sample attribution & metering."""

    def __init__(
        self,
        upstream_base_url: str,
        upstream_api_key: str,
        *,
        log_path: Path | None = None,
        bind_host: str = "0.0.0.0",
        bind_port: int = 0,
        timeout: float = 300.0,
    ) -> None:
        self.upstream_base_url = upstream_base_url.rstrip("/")
        self._upstream_api_key = upstream_api_key
        self.proxy_token = "cp-bench-" + secrets.token_hex(16)
        self.log_path = log_path
        self.bind_host = bind_host
        self.bind_port = bind_port
        self.timeout = timeout

        self._client: httpx.AsyncClient | None = None
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self.port: int = 0

        self._counts: dict[str, int] = defaultdict(int)
        self._records: dict[str, list[RequestMetric]] = defaultdict(list)
        self._write_lock = asyncio.Lock()

    async def start(self) -> int:
        if self._runner is not None:
            return self.port
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=30.0, read=self.timeout, write=60.0, pool=30.0),
            follow_redirects=False,
        )
        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_route("*", "/s/{run_tag}/{tail:.*}", self._handle)
        app.router.add_get("/health", self._health)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.bind_host, self.bind_port)
        await self._site.start()
        sockets = self._site._server.sockets  # type: ignore[union-attr]
        self.port = int(sockets[0].getsockname()[1])
        return self.port

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def container_base_url(self, run_tag: str, *, host: str = "host.docker.internal") -> str:
        return f"http://{host}:{self.port}/s/{quote(run_tag, safe='')}/v1"

    def host_base_url(self, run_tag: str) -> str:
        return f"http://127.0.0.1:{self.port}/s/{quote(run_tag, safe='')}/v1"

    def records_for(self, run_tag: str) -> list[dict[str, Any]]:
        return [r.to_dict() for r in self._records.get(run_tag, [])]

    def summary_for(self, run_tag: str) -> dict[str, Any]:
        recs = self._records.get(run_tag, [])
        ttfts = [r.ttft_ms for r in recs if r.ttft_ms is not None]
        totals = [r.total_ms for r in recs]
        in_tok = sum(r.input_tokens for r in recs)
        cached = sum(r.cached_tokens for r in recs)
        out_tok = sum(r.output_tokens for r in recs)
        reasoning_tok = sum(r.reasoning_tokens for r in recs)
        peak_in = max((r.input_tokens for r in recs), default=0)
        errors = [r for r in recs if r.error or r.http_status >= 400]
        return {
            "requests": len(recs),
            "http_errors": len(errors),
            "input_tokens": in_tok,
            "cached_tokens": cached,
            "cache_hit_ratio": round(cached / in_tok, 4) if in_tok > 0 else None,
            "output_tokens": out_tok,
            "reasoning_tokens": reasoning_tok,
            "peak_input_tokens": peak_in,
            "reasoning_messages_sent_total": sum(r.reasoning_messages_sent for r in recs),
            "responses_with_reasoning": sum(1 for r in recs if r.reasoning_chars > 0),
            "first_ttft_ms": round(ttfts[0], 2) if ttfts else None,
            "mean_ttft_ms": round(sum(ttfts) / len(ttfts), 2) if ttfts else None,
            "total_model_ms": round(sum(totals), 2),
        }

    async def _health(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "port": self.port})

    async def _record(self, metric: RequestMetric) -> None:
        self._records[metric.run_tag].append(metric)
        if self.log_path is not None:
            line = json.dumps(metric.to_dict(), ensure_ascii=False) + "\n"
            async with self._write_lock:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with self.log_path.open("a", encoding="utf-8") as fh:
                    fh.write(line)

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        auth = request.headers.get("Authorization", "")
        if auth != f"Bearer {self.proxy_token}":
            return web.json_response({"error": "unauthorized proxy token"}, status=401)

        run_tag = unquote(request.match_info["run_tag"])
        tail = request.match_info["tail"].lstrip("/")
        if tail.startswith("v1/"):
            upstream_tail = tail[3:]
        elif tail == "v1":
            upstream_tail = ""
        else:
            upstream_tail = tail
        upstream_url = f"{self.upstream_base_url}/{upstream_tail}" if upstream_tail else self.upstream_base_url
        if request.query_string:
            upstream_url = f"{upstream_url}?{request.query_string}"

        body = await request.read()
        self._counts[run_tag] += 1
        metric = RequestMetric(
            run_tag=run_tag,
            request_index=self._counts[run_tag],
            started_at=time.time(),
            path="/" + tail,
            request_bytes=len(body),
        )

        # Parse non-destructively for telemetry only; forward raw `body` untouched.
        if body:
            try:
                parsed = json.loads(body)
                if isinstance(parsed, dict):
                    metric.model = str(parsed.get("model") or "")
                    metric.stream = bool(parsed.get("stream", False))
                    msgs = parsed.get("messages")
                    if isinstance(msgs, list):
                        metric.message_count = len(msgs)
                        metric.reasoning_messages_sent = sum(
                            1 for m in msgs
                            if isinstance(m, dict) and bool(m.get("reasoning_content"))
                        )
                    tools = parsed.get("tools")
                    if isinstance(tools, list):
                        metric.tool_count = len(tools)
            except Exception:
                pass

        forward_headers: dict[str, str] = {}
        for k, v in request.headers.items():
            if k.lower() in _HOP_BY_HOP or k.lower() == "authorization":
                continue
            forward_headers[k] = v
        forward_headers["Authorization"] = f"Bearer {self._upstream_api_key}"
        forward_headers["Accept-Encoding"] = "identity"

        assert self._client is not None
        started = time.monotonic()
        tool_names_by_index: dict[int, str] = {}
        sse_buf = bytearray()

        def _inspect_sse_payload(payload: str) -> None:
            if not payload or payload == "[DONE]":
                return
            try:
                obj = json.loads(payload)
            except Exception:
                return
            if not isinstance(obj, dict):
                return
            if isinstance(obj.get("usage"), dict):
                _extract_usage(metric, obj["usage"])
            choices = obj.get("choices")
            if not isinstance(choices, list) or not choices:
                return
            c0 = choices[0]
            if not isinstance(c0, dict):
                return
            fr = c0.get("finish_reason")
            if fr:
                metric.finish_reason = str(fr)
            delta = c0.get("delta")
            if isinstance(delta, dict):
                rc = delta.get("reasoning_content")
                if isinstance(rc, str) and rc:
                    metric.reasoning_chars += len(rc)
                    if metric.ttft_ms is None:
                        metric.ttft_ms = (time.monotonic() - started) * 1000.0
                ct = delta.get("content")
                if isinstance(ct, str) and ct:
                    metric.content_chars += len(ct)
                    if metric.ttft_ms is None:
                        metric.ttft_ms = (time.monotonic() - started) * 1000.0
                tcs = delta.get("tool_calls")
                if isinstance(tcs, list):
                    for tc in tcs:
                        if not isinstance(tc, dict):
                            continue
                        if metric.ttft_ms is None:
                            metric.ttft_ms = (time.monotonic() - started) * 1000.0
                        idx = tc.get("index", len(tool_names_by_index))
                        fn = tc.get("function")
                        if isinstance(fn, dict) and fn.get("name"):
                            tool_names_by_index[int(idx)] = str(fn["name"])

        try:
            async with self._client.stream(
                request.method,
                upstream_url,
                headers=forward_headers,
                content=body,
            ) as upstream:
                metric.http_status = upstream.status_code
                metric.headers_ms = (time.monotonic() - started) * 1000.0

                resp_headers: dict[str, str] = {}
                for k, v in upstream.headers.items():
                    if k.lower() in _HOP_BY_HOP or k.lower() == "content-encoding":
                        continue
                    resp_headers[k] = v

                content_type = upstream.headers.get("content-type", "")
                is_sse = metric.stream or "text/event-stream" in content_type.lower()

                if is_sse:
                    resp = web.StreamResponse(status=upstream.status_code, headers=resp_headers)
                    await resp.prepare(request)
                    client_disconnected = False
                    async for chunk in upstream.aiter_bytes():
                        if not chunk:
                            continue
                        if not client_disconnected:
                            try:
                                await resp.write(chunk)
                            except (ConnectionResetError, web.HTTPException, RuntimeError):
                                client_disconnected = True
                        sse_buf.extend(chunk)
                        while b"\n" in sse_buf:
                            raw_line, _, rest = sse_buf.partition(b"\n")
                            sse_buf = bytearray(rest)
                            line = raw_line.decode("utf-8", errors="ignore").strip()
                            if line.startswith("data:"):
                                _inspect_sse_payload(line[5:].strip())
                    if sse_buf:
                        line = sse_buf.decode("utf-8", errors="ignore").strip()
                        if line.startswith("data:"):
                            _inspect_sse_payload(line[5:].strip())
                    if not client_disconnected:
                        try:
                            await resp.write_eof()
                        except (ConnectionResetError, web.HTTPException, RuntimeError):
                            pass
                    if tool_names_by_index:
                        metric.tool_calls_emitted = [tool_names_by_index[i] for i in sorted(tool_names_by_index)]
                    return resp

                raw_resp = await upstream.aread()
                metric.ttft_ms = (time.monotonic() - started) * 1000.0
                try:
                    obj = json.loads(raw_resp)
                    if isinstance(obj, dict):
                        if isinstance(obj.get("usage"), dict):
                            _extract_usage(metric, obj["usage"])
                        choices = obj.get("choices")
                        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                            c0 = choices[0]
                            metric.finish_reason = str(c0.get("finish_reason") or "")
                            msg = c0.get("message") or {}
                            if isinstance(msg, dict):
                                if isinstance(msg.get("reasoning_content"), str):
                                    metric.reasoning_chars = len(msg["reasoning_content"])
                                if isinstance(msg.get("content"), str):
                                    metric.content_chars = len(msg["content"])
                                if isinstance(msg.get("tool_calls"), list):
                                    metric.tool_calls_emitted = [
                                        str((tc.get("function") or {}).get("name") or "")
                                        for tc in msg["tool_calls"]
                                        if isinstance(tc, dict)
                                    ]
                except Exception:
                    pass
                return web.Response(status=upstream.status_code, body=raw_resp, headers=resp_headers)
        except Exception as exc:
            metric.error = f"{type(exc).__name__}: {exc}"[:500]
            return web.json_response({"error": {"message": metric.error, "type": "proxy_error"}}, status=502)
        finally:
            metric.total_ms = (time.monotonic() - started) * 1000.0
            await self._record(metric)
