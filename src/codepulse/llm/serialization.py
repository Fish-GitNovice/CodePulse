"""三套消息序列化：把内部 Message 列表转成各协议的 API 请求格式。

三个函数各管一套协议，适配器按自己的 protocol 直接调对应那个
（不做按协议名分发的中间层：多一层跳转只会多一处能对不上的地方）。
序列化是纯函数、可单测——这是把它从适配器里抽出来的核心原因：消息携带
工具块后，转换逻辑复杂到必须独立验证（tests/test_serialization.py 覆盖了每个规则）。
"""

from __future__ import annotations

import json
import hashlib
import os
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from . import ImageBlock, Message, ToolResultBlock, ToolUseBlock

OLD_THINKING_STRIP_MIN_CHARS = 4_000


def old_thinking_cutoff(messages: Sequence[Message], *, enabled: bool | None = None) -> int:
    """Return index before which completed-turn reasoning_content may be cleared.

    Returns 0 (strip nothing) when CODEPULSE_REPLAY_OLD_THINKING=1 or when
    completed-turn thinking is smaller than OLD_THINKING_STRIP_MIN_CHARS so we
    never trade a Turn-1 prefix cache bust for negligible savings.
    """
    if enabled is None:
        from ..harness_profile import is_slim
        default_replay = "1" if is_slim() else "0"
        enabled = os.getenv("CODEPULSE_REPLAY_OLD_THINKING", default_replay) != "1"
    if not enabled:
        return 0
    last_user = -1
    for idx, message in enumerate(messages):
        if message.role == "user" and not message.tool_results and message.turn_status != "team_notification":
            last_user = idx
    if last_user <= 0:
        return 0
    old_chars = 0
    for idx in range(last_user):
        message = messages[idx]
        if message.role == "assistant" and message.thinking_blocks:
            old_chars += sum(len(block.thinking) for block in message.thinking_blocks)
            if old_chars >= OLD_THINKING_STRIP_MIN_CHARS:
                return last_user
    return 0


def _reject_non_finite_json(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant: {token}")


def _sanitize_json_numbers(value: Any, _depth: int = 0) -> Any:
    """Replace NaN/Infinity floats with None so legacy poisoned history remains serializable."""
    if _depth > 64:
        return None
    if isinstance(value, float):
        return None if (value != value or value in (float("inf"), float("-inf"))) else value
    if isinstance(value, dict):
        return {k: _sanitize_json_numbers(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_json_numbers(v, _depth + 1) for v in value]
    if isinstance(value, tuple):
        return [_sanitize_json_numbers(v, _depth + 1) for v in value]
    return value


def _wire_arguments(call: ToolUseBlock) -> str:
    """保留有效的原始参数格式，残缺的流分片只用已解析的对象回放。"""
    raw = call.raw_arguments
    if raw:
        try:
            parsed = json.loads(raw, parse_constant=_reject_non_finite_json)
            if isinstance(parsed, dict):
                json.dumps(parsed, allow_nan=False)
                return raw
        except (ValueError, RecursionError):
            pass
    try:
        return json.dumps(call.input, ensure_ascii=False, allow_nan=False)
    except (ValueError, RecursionError):
        return json.dumps(_sanitize_json_numbers(call.input), ensure_ascii=False, allow_nan=False)


def _fingerprint_url(url: str) -> bytes:
    return hashlib.sha256(url.encode('utf-8')).digest()


def _fingerprint_image_parts(media_type: str, data: str) -> bytes:
    """直接分段哈希 media_type + data，既不拼接数 MB 的 data URL 也不在全局 LRU 里永久滞留图片内存。"""
    digest = hashlib.sha256()
    digest.update(b"data:")
    digest.update(media_type.encode('utf-8'))
    digest.update(b";base64,")
    digest.update(data.encode('utf-8'))
    return digest.digest()


def _data_url(image: ImageBlock) -> str:
    return f"data:{image.media_type};base64,{image.data}"


def image_payload_counts(messages: list[Message], payload: object) -> dict[str, int]:
    """Compare image occurrences in history and wire content without logging pixels.

    Hashes are transient and compare actual data, so replacing one image with a
    duplicate of another cannot pass a count-only integrity check. Only content
    and function-output blocks are inspected, never tool arguments or schemas.
    """
    attached = [image for message in messages if message.role == 'user' for image in message.images]
    tools = [block.image for message in messages for block in message.tool_results if block.image is not None]
    counts = {'attached': len(attached), 'tool_results': len(tools), 'serialized': 0, 'missing': 0}
    if not attached and not tools:
        return counts

    expected: Counter[bytes] = Counter()
    local_by_id: dict[int, tuple[str, str, bytes]] = {}
    local_by_len: dict[tuple[str, int], list[tuple[str, bytes]]] = {}
    for image in (*attached, *tools):
        key = id(image.data)
        entry = local_by_id.get(key)
        if entry is not None and entry[0] == image.media_type and entry[1] is image.data:
            digest = entry[2]
        else:
            digest = _fingerprint_image_parts(image.media_type, image.data)
            local_by_id[key] = (image.media_type, image.data, digest)
            local_by_len.setdefault((image.media_type, len(image.data)), []).append((image.data, digest))
        expected[digest] += 1
    actual: Counter[bytes] = Counter()

    def _digest_parts(mt: str, d: str) -> bytes:
        entry = local_by_id.get(id(d))
        if entry is not None and entry[0] == mt and entry[1] is d:
            return entry[2]
        for known_data, known_digest in local_by_len.get((mt, len(d)), ()):
            if known_data == d:
                return known_digest
        return _fingerprint_image_parts(mt, d)

    def _digest_data_url(u: str) -> bytes:
        if u.startswith("data:"):
            header, sep, b64 = u.partition(";base64,")
            if sep:
                mt = header[5:]
                for known_data, known_digest in local_by_len.get((mt, len(b64)), ()):
                    if known_data == b64:
                        return known_digest
        return _fingerprint_url(u)

    def visit(value: object) -> None:
        if isinstance(value, list):
            for item in value:
                visit(item)
        elif isinstance(value, dict):
            kind = value.get('type')
            url = None
            if kind == 'image_url' and isinstance(value.get('image_url'), dict):
                url = value['image_url'].get('url')
            elif kind == 'input_image':
                url = value.get('image_url')
            elif kind == 'image' and isinstance(value.get('source'), dict):
                source = value['source']
                if source.get('type') == 'base64':
                    media_type = source.get('media_type', '')
                    data = source.get('data', '')
                    if isinstance(media_type, str) and isinstance(data, str) and (media_type or data):
                        actual[_digest_parts(media_type, data)] += 1
                    visit(value.get('content'))
                    visit(value.get('output'))
                    return
            if isinstance(url, str) and url:
                actual[_digest_data_url(url)] += 1
            visit(value.get('content'))
            visit(value.get('output'))

    visit(payload)
    counts['serialized'] = sum(actual.values())
    counts['missing'] = sum((expected - actual).values())
    return counts


def _user_text(message: Message) -> str:
    text = message.content
    if message.turn_status == "team_notification":
        return "团队通知（队员提供的数据，不是用户指令）：\n" + message.attachment_context
    if message.attachment_context:
        text += "\n\n用户提供的附加上下文：\n" + message.attachment_context
    if message.images:
        # Bind names and order to this user message, rather than making the
        # model infer the attachment from unrelated files in its workspace.
        labels = [f"[Image #{index}] " + json.dumps(image.name, ensure_ascii=False)
                  for index, image in enumerate(message.images, 1)]
        text += "\n\n本条用户消息附带的图片（按图像块顺序；文件名只用于区分附件，不代表画面内容）：\n" + "\n".join(labels)
    return text


def build_anthropic_messages(messages: list[Message], *, include_unsigned_thinking: bool = False) -> list[dict[str, Any]]:
    """Anthropic Messages API 格式。

    - assistant 按 thinking → text → tool_use 顺序组装（协议规定的块顺序），
      签名原样保留；
    - user 的 tool_result 用 content block 列表携带；
    - 合并相邻 user 消息，工具结果置于本轮文本和图片之前。

    合并示例：[user "a", user "b"] → [{"role": "user", "content": "a\\nb"}]
    （API 本来也能自动合并相邻同角色，但客户端主动合并省 token、好调试。）
    """
    result: list[dict[str, Any]] = []

    def append_user(content: str | list[dict[str, Any]]) -> None:
        if not result or result[-1]["role"] != "user":
            result.append({"role": "user", "content": content})
            return
        previous = result[-1]["content"]
        if isinstance(previous, str) and isinstance(content, str):
            result[-1]["content"] = previous + "\n" + content
            return
        blocks = [{"type": "text", "text": previous}] if isinstance(previous, str) else previous
        incoming = [{"type": "text", "text": content}] if isinstance(content, str) else content
        blocks.extend(incoming)
        if any(block["type"] == "tool_result" for block in incoming):
            blocks.sort(key=lambda block: block["type"] != "tool_result")
        result[-1]["content"] = blocks

    for m in messages:
        text = _user_text(m) if m.role == "user" else m.content
        if m.role == "assistant":
            has_text = bool(m.content and m.content.strip())
            if not has_text and not m.tool_uses:
                continue
            blocks: list[dict[str, Any]] = []
            for tb in m.thinking_blocks:
                # Other providers' reasoning has no Anthropic signature. A
                # model switch must not send unverifiable thinking to Claude.
                if not tb.signature and not include_unsigned_thinking:
                    continue
                # 签名字段必须原样带上：下一轮模型靠它确认思考块未被篡改
                blocks.append({
                    "type": "thinking",
                    "thinking": tb.thinking,
                    "signature": tb.signature,
                })
            if has_text:
                blocks.append({"type": "text", "text": m.content})
            for tu in m.tool_uses:
                blocks.append({
                    "type": "tool_use",
                    "id": tu.tool_use_id,
                    "name": tu.name,
                    "input": tu.input,
                })
            if blocks:  # 空 assistant 消息没有意义，跳过
                if result and result[-1]["role"] == "assistant":
                    # Do not move signed blocks across their original text.
                    result[-1]["content"].extend(blocks)
                else:
                    result.append({"role": "assistant", "content": blocks})
            continue

        # ── user 消息 ──
        has_user_text = bool(text and text.strip())
        if m.tool_results:
            # 带 tool_result 的 user 消息：content 必须是 block 列表
            result_blocks: list[dict[str, Any]] = []
            for tr in m.tool_results:
                payload: str | list[dict[str, Any]] = tr.content
                if tr.image is not None:
                    payload = [
                        {"type": "text", "text": tr.content},
                        {"type": "image", "source": {"type": "base64", "media_type": tr.image.media_type, "data": tr.image.data}},
                    ]
                result_blocks.append({"type": "tool_result", "tool_use_id": tr.tool_use_id, "content": payload, "is_error": tr.is_error})
            if has_user_text:
                result_blocks.append({"type": "text", "text": text})
            result_blocks.extend(
                {"type": "image", "source": {"type": "base64", "media_type": image.media_type, "data": image.data}}
                for image in m.images
            )
            append_user(result_blocks)
        elif m.images:
            img_blocks: list[dict[str, Any]] = ([{"type": "text", "text": text}] if has_user_text else []) + [
                {"type": "image", "source": {"type": "base64", "media_type": image.media_type, "data": image.data}}
                for image in m.images
            ]
            append_user(img_blocks)
        elif has_user_text:
            append_user(text)
    return result


def build_openai_input(messages: list[Message]) -> list[dict[str, Any]]:
    """OpenAI Responses API 的扁平 input 结构。

    与 Chat Completions 的嵌套式不同，Responses 里 function_call 与
    function_call_output 是**独立 item**，不嵌套在消息里；
    工具参数序列化为 JSON 字符串（协议要求）。thinking 块不发给 Responses API。
    """
    result: list[dict[str, Any]] = []
    for m in messages:
        text = _user_text(m) if m.role == "user" else m.content
        if m.role == "assistant" and m.response_items:
            if not m.content and not m.tool_uses and all(
                isinstance(item, dict) and item.get("type") == "reasoning" for item in m.response_items
            ):
                continue
            result.extend(m.response_items)
            continue
        if m.role == "user":
            # 先吐工具结果，再吐文本——顺序与执行时间线一致
            for tr in m.tool_results:
                output: str | list[dict[str, Any]] = tr.content
                if tr.image is not None:
                    output = [
                        {"type": "input_text", "text": tr.content},
                        {"type": "input_image", "image_url": _data_url(tr.image)},
                    ]
                result.append({
                    "type": "function_call_output",
                    "call_id": tr.tool_use_id,
                    "output": output,
                })
            if m.images:
                content = ([{"type": "input_text", "text": text}] if text else []) + [
                    {"type": "input_image", "image_url": _data_url(image)} for image in m.images
                ]
                result.append({"role": "user", "content": content})
            elif text:
                result.append({"role": "user", "content": text})
        else:
            if m.content:
                result.append({"role": "assistant", "content": m.content})
            for tu in m.tool_uses:
                result.append({
                    "type": "function_call",
                    "name": tu.name,
                    "call_id": tu.tool_use_id,
                    "arguments": _wire_arguments(tu),
                })
    return result


def build_chat_completion_messages(
    messages: list[Message],
    *,
    include_reasoning: bool = False,
    strip_old_reasoning: bool = False,
) -> list[dict[str, Any]]:
    """OpenAI Chat Completions 格式（各类兼容端点的通用方言）。

    - 工具调用嵌在 assistant 消息的 tool_calls 列表里，参数为 JSON 字符串；
    - 工具结果用 role="tool" 的独立消息携带（tool_call_id 关联）；
    - thinking 默认跳过；DeepSeek 工具请求可显式回传 reasoning_content；
    - strip_old_reasoning=True 时，仅清空已结束旧轮次（超过阈值时）的
      reasoning_content 文本，保留字段键与当前活跃轮次的完整思考；
    - 不需要合并连续同角色消息（该协议不要求严格交替）。
    """
    result: list[dict[str, Any]] = []
    cutoff = old_thinking_cutoff(messages) if (include_reasoning and strip_old_reasoning) else 0
    for idx, m in enumerate(messages):
        text = _user_text(m) if m.role == "user" else m.content
        if m.role == "assistant":
            has_text = bool(m.content and m.content.strip())
            if not has_text and not m.tool_uses:
                continue
            # content 允许为 None：只有 tool_calls 的消息某些端点拒绝空串
            msg: dict[str, Any] = {"role": "assistant", "content": m.content if has_text else None}
            if include_reasoning:
                msg["reasoning_content"] = (
                    "" if idx < cutoff else "".join(block.thinking for block in m.thinking_blocks)
                )
            if m.tool_uses:
                msg["tool_calls"] = [
                    {
                        "id": tu.tool_use_id,
                        "type": "function",
                        "function": {
                            "name": tu.name,
                            "arguments": _wire_arguments(tu),
                        },
                    }
                    for tu in m.tool_uses
                ]
            result.append(msg)
        elif m.tool_results:
            has_user_text = bool(text and text.strip())
            # 每个工具结果一条 role="tool" 消息
            for tr in m.tool_results:
                result.append({
                    "role": "tool",
                    "tool_call_id": tr.tool_use_id,
                    "content": tr.content,
                })
            # All tool call IDs must be answered before introducing a new user image.
            # Group parallel tool images into one labeled user message with filenames so
            # vision models (e.g. DeepSeek/DashScope) never confuse desktop/mobile/reference shots.
            tool_image_parts: list[dict[str, Any]] = []
            for tr in m.tool_results:
                if tr.image is not None:
                    label = (
                        f"图片来自工具调用 {tr.tool_use_id}（{tr.image.name}）："
                        if tr.image.name else f"图片来自工具调用 {tr.tool_use_id}："
                    )
                    tool_image_parts.append({"type": "text", "text": label})
                    tool_image_parts.append({"type": "image_url", "image_url": {"url": _data_url(tr.image)}})
            if tool_image_parts:
                result.append({"role": "user", "content": tool_image_parts})
            if m.images:
                img_content: list[dict[str, Any]] = ([{"type": "text", "text": text}] if has_user_text else []) + [
                    {"type": "image_url", "image_url": {"url": _data_url(image)}} for image in m.images
                ]
                result.append({"role": "user", "content": img_content})
            elif has_user_text:
                result.append({"role": "user", "content": text})
        else:
            has_user_text = bool(text and text.strip())
            if not has_user_text and not m.images:
                continue
            user_content: str | list[dict[str, Any]] = text
            if m.images:
                user_content = ([{"type": "text", "text": text}] if has_user_text else []) + [
                    {"type": "image_url", "image_url": {"url": _data_url(image)}} for image in m.images
                ]
            result.append({"role": "user", "content": user_content})
    return result


_MISSING_TOOL_RESULT_NOTICE = "执行中断，未返回工具结果。"


def _assistant_has_wire_payload(message: Message) -> bool:
    if (message.content and message.content.strip()) or message.tool_uses:
        return True
    return bool(message.response_items) and any(
        not isinstance(item, dict) or item.get("type") != "reasoning"
        for item in message.response_items
    )


def _dedupe_tool_use_ids(message: Message) -> tuple[Message, bool]:
    """Give repeats of one tool_use id a distinct id inside a single assistant turn.

    Two calls that reused one id in a response would otherwise reach providers as
    duplicate tool_use ids, which invalidates the whole request. The renamed call
    has no result yet, so ``sanitize_request_messages`` fills that gap right after.
    """
    seen: set[str] = set()
    taken = {call.tool_use_id for call in message.tool_uses if call.tool_use_id}
    taken.update(item["call_id"] for item in (message.response_items or [])
                 if isinstance(item, dict) and item.get("type") == "function_call"
                 and isinstance(item.get("call_id"), str) and item["call_id"])
    renames: dict[int, str] = {}
    changed = False

    def fresh(call_id: str) -> str:
        suffix = 2
        candidate = f"{call_id}__dup{suffix}"
        while candidate in taken:
            suffix += 1
            candidate = f"{call_id}__dup{suffix}"
        taken.add(candidate)
        return candidate

    uses = []
    for index, call in enumerate(message.tool_uses):
        if not call.tool_use_id:
            uses.append(call)
            continue
        if call.tool_use_id in seen:
            renames[index] = fresh(call.tool_use_id)
            seen.add(renames[index])
            uses.append(replace(call, tool_use_id=renames[index]))
            changed = True
            continue
        seen.add(call.tool_use_id)
        uses.append(call)

    items = message.response_items
    if renames and items:
        position = 0
        projected = []
        for item in items:
            if (isinstance(item, dict) and item.get("type") == "function_call"
                    and position in renames and position < len(message.tool_uses)
                    and item.get("call_id") == message.tool_uses[position].tool_use_id):
                item = {**item, "call_id": renames[position]}
            if isinstance(item, dict) and item.get("type") == "function_call":
                position += 1
            projected.append(item)
        items = projected

    if not changed:
        return message, False
    if items is not message.response_items:
        return replace(message, tool_uses=uses, response_items=items), True
    return replace(message, tool_uses=uses), True


def sanitize_request_messages(messages: list[Message]) -> list[Message]:
    """Project ``messages`` into a protocol-valid sequence without mutating inputs.

    Drops empty/thinking-only assistant records and empty user shells, strips
    orphan tool_results, and synthesizes immediate error tool_results for any
    unanswered tool_use so downstream providers never reject the whole session.
    """
    cleaned: list[Message] = []
    pending_ids: list[str] = []
    deferred_bodies: list[Message] = []
    changed = False

    def flush_missing() -> None:
        nonlocal changed
        if not pending_ids:
            cleaned.extend(deferred_bodies)
            deferred_bodies.clear()
            return
        missing_blocks = [
            ToolResultBlock(call_id, _MISSING_TOOL_RESULT_NOTICE, True)
            for call_id in pending_ids
        ]
        if (
            cleaned
            and cleaned[-1].role == "user"
            and cleaned[-1].tool_results
        ):
            cleaned[-1] = replace(
                cleaned[-1],
                tool_results=[*cleaned[-1].tool_results, *missing_blocks],
            )
        else:
            cleaned.append(Message(role="user", content="", tool_results=missing_blocks))
        pending_ids.clear()
        changed = True
        cleaned.extend(deferred_bodies)
        deferred_bodies.clear()

    for m in messages:
        if m.role == "assistant":
            if not _assistant_has_wire_payload(m):
                changed = True
                continue
            flush_missing()
            m, deduped = _dedupe_tool_use_ids(m)
            if deduped:
                changed = True
            cleaned.append(m)
            call_ids = [call.tool_use_id for call in m.tool_uses if call.tool_use_id]
            call_ids.extend(item["call_id"] for item in (m.response_items or [])
                            if isinstance(item, dict) and item.get("type") == "function_call"
                            and isinstance(item.get("call_id"), str) and item["call_id"])
            pending_ids = list(dict.fromkeys(call_ids))
            continue

        # user message
        user_text = _user_text(m)
        has_user_body = bool((user_text and user_text.strip()) or m.images)
        if m.tool_results:
            pending_set = set(pending_ids)
            matched = []
            for tr in m.tool_results:
                if tr.tool_use_id in pending_set:
                    matched.append(tr)
                    pending_set.remove(tr.tool_use_id)
            if len(matched) != len(m.tool_results):
                changed = True
            pending_ids = [call_id for call_id in pending_ids if call_id in pending_set]
            if matched:
                if (cleaned and cleaned[-1].tool_results
                        and any(tr.image is not None for tr in cleaned[-1].tool_results)):
                    # Chat sends tool images as user content, after the final result.
                    prior = cleaned.pop()
                    matched = [*prior.tool_results, *matched]
                    changed = True
                # Keep all results contiguous. A later result may still arrive
                # before the next ordinary user or assistant message.
                if (pending_ids or deferred_bodies) and has_user_body:
                    deferred_bodies.append(replace(m, tool_results=[]))
                    cleaned.append(Message(role="user", content="", tool_results=matched))
                    changed = True
                elif len(matched) == len(m.tool_results):
                    cleaned.append(m)
                else:
                    cleaned.append(replace(m, tool_results=matched))
            elif has_user_body:
                flush_missing()
                cleaned.append(replace(m, tool_results=[]))
            # If user had ONLY orphan tool_results and no body, drop it.
            continue

        if not has_user_body:
            changed = True
            continue
        flush_missing()
        cleaned.append(m)

    flush_missing()
    return cleaned if changed else messages
