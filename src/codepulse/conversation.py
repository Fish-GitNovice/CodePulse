"""对话管理器：维护单次会话内的多轮消息历史。

LLM API 是无状态的，"记住上下文"全靠客户端每轮把完整历史重新发送，
所以这个列表是 Agent 的核心状态。序列化到各家协议格式由 llm.serialization
负责，这里只管追加、读取和 token 估算。

估算用上一轮完整输入、缓存与输出 usage 作锚点，之后按增量内容的
token 估算单位外推（CJK 字符按每字 1 token、其余按 3.5 字符 1 token，
见 text_units）；OpenAI 输入已包含缓存时不重复计入。
锚点对应实际发送的消息副本和已保存的回复，历史替换后重置锚点。
"""

from __future__ import annotations

import itertools
import json
import logging
import re
import threading
import time
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Callable

from .llm import ImageBlock, Message, ThinkingBlock, ToolResultBlock, ToolUseBlock

# CJK 统一表意文字、扩展 A、日文假名、韩文谚文、CJK 标点与全角符号。
_CJK_RE = re.compile(r"[\u3000-\u9fff\uac00-\ud7af\uff00-\uffef\U00020000-\U0002fa1f\U00030000-\U0003347f]")
_CJK_RUN_RE = re.compile(r"[\u3000-\u9fff\uac00-\ud7af\uff00-\uffef\U00020000-\U0002fa1f\U00030000-\U0003347f]+")
# 密集 ASCII 结构符/数字（JSON 标点、数字 CSV、符号流在 BPE 中约 1.5~2 字符/token，远高于英文散文的 3.5）。
_DENSE_ASCII_DEL = dict.fromkeys(map(ord, '0123456789{}[]":,;/\\|<>@#$%^&*+~`='), None)
_CONVERSATION_IDS = itertools.count(1)


def _text_weight(text: str) -> int:
    """Integer sevenths of a unit, additive across arbitrary transport chunks."""
    rest = text if text.isascii() else _CJK_RUN_RE.sub("", text)
    dense = len(rest) - len(rest.translate(_DENSE_ASCII_DEL))
    return 7 * (len(text) - len(rest)) + 2 * (len(rest) + dense)


class StreamUnits:
    """One carry per stream channel. Never retain the underlying text."""

    def __init__(self) -> None:
        self._carry = 0

    def feed(self, text: str) -> int:
        whole, self._carry = divmod(self._carry + _text_weight(text), 7)
        return whole


def text_units(text: str) -> int:
    """文本的 token 估算单位：CJK 按每字 1 token，英文散文按 3.5 字符/token，密集数字/JSON 标点按约 1.75 字符/token。

    单一 3.5 字符/token 的口径按英文散文校准；中文及密集 JSON/数字 CSV 在 BPE 下
    会被低估 2~3 倍——主动压缩因此触发偏晚，更容易撞上下文上限。预算检查的方向性
    是「高估只提前压缩，低估才撞上下文上限」，所以对 CJK 与密集 ASCII 字符采用更高权重。
    """
    if not text:
        return 0
    return _text_weight(text) // 7


def _block_breakdown(m: Message) -> tuple[int, int, int, int]:
    """四类估算单位 `(text, thinking, tool, attach)`，`_block_units` 是它们的和。

    每图 1500 的预留、thinking+signature 合计这些口径只在这里写一遍：
    上下文弹层的构成拆分与总量共用它，不会各改各的。
    """
    text = text_units(m.content)
    # 视觉模型按图片分辨率计费；沿用每图约 1500 token 的预留（旧口径 5250 字符 ÷ 3.5）。
    attach = text_units(m.attachment_context) + len(m.images) * 1_500
    tool = sum(text_units(tu.raw_arguments or json.dumps(tu.input, ensure_ascii=False)) for tu in m.tool_uses)
    tool += sum(text_units(result.content) + (1_500 if result.image else 0) for result in m.tool_results)
    thinking = sum(text_units(block.thinking) + text_units(block.signature) for block in m.thinking_blocks)
    return text, thinking, tool, attach


def _block_units(m: Message) -> int:
    """按 anthropic / chat-completions 的口径计量：正文 + 工具参数 + 工具结果 + thinking。"""
    return sum(_block_breakdown(m))


def _message_units_detailed(m: Message) -> tuple[int, tuple[int, int, int, int]]:
    """单条消息的 token 估算单位与块口径拆分，一次遍历同时给出。

    单位取两种协议口径里更大的那个（口径同 _message_chars）；拆分只覆盖
    块口径——response_items 只参与总量取 max，不进四类分项。
    """
    breakdown = _block_breakdown(m)
    units = sum(breakdown)
    if m.response_items:
        items = sum(text_units(json.dumps(item, ensure_ascii=False)) for item in m.response_items)
        units = max(items, units)
    return units, breakdown


def _message_units(m: Message) -> int:
    """单条消息的 token 估算单位，取两种协议口径里更大的那个（口径同 _message_chars）。"""
    return _message_units_detailed(m)[0]


def _block_chars(m: Message) -> int:
    """按 anthropic / chat-completions 的口径计量：正文 + 工具参数 + 工具结果 + thinking。"""
    total = len(m.content)
    total += len(m.attachment_context)
    total += len(m.images) * 5_250
    for tu in m.tool_uses:
        total += len(json.dumps(tu.input, ensure_ascii=False))
    # Base64 length is a transport detail, while vision models charge by image
    # resolution. Reserve a modest per-image budget until actual usage arrives.
    total += sum(len(result.content) + (5_250 if result.image else 0) for result in m.tool_results)
    total += sum(len(block.thinking) + len(block.signature) for block in m.thinking_blocks)
    return total


def _message_chars(m: Message) -> int:
    """单条消息的字符量，取两种协议口径里更大的那个。

    OpenAI Responses 只发 `response_items`（items 里已含正文、推理与工具调用）；
    anthropic 与 chat-completions 则按 content + tool_uses + thinking_blocks 组装。
    一条 assistant 消息可能同时带两组数据（Responses 收流时两者都填），而下一轮
    由哪个 provider 发送并不知道——早前这里"有 items 就提前返回"，于是同一会话
    换协议续答时估算口径对不上。取较大值保证不会低于任一协议的实际载荷。
    """
    items = sum(len(json.dumps(item, ensure_ascii=False)) for item in m.response_items)
    return max(items, _block_chars(m))


@dataclass(frozen=True, slots=True)
class UsageAnchor:
    input_tokens: int | None = None
    units: int = 0
    overhead: int = 0
    model: str = ""
    provider: str = ""
    window: int = 0
    raw_units: int | None = None
    replay_thinking: bool | None = None
    breakdown: tuple[int, int, int, int] | None = None


@dataclass
class Conversation:
    history: list[Message] = field(default_factory=list)
    on_append: Callable[[Message], None] | None = field(default=None, repr=False)
    on_replace: Callable[[list[Message]], None] | None = field(default=None, repr=False)
    on_patch: Callable[[tuple[int, int, str, dict[str, Any]]], None] | None = field(default=None, init=False, repr=False)
    # 估算锚点：上一轮 provider 报的 usage 总量 + 当时的估算单位量。
    # 只需这两个值：estimate_tokens() 用「锚点 token + 单位增量」外推。
    # （原先还存了 output / cache_read / cache_creation 三个分量，但全仓无读取方，
    #   已删除：留着只会让人以为估算用到了它们。）
    _anchor_input_tokens: int | None = field(default=None, repr=False)
    _anchor_units: int = field(default=0, repr=False)
    _anchor_overhead_tokens: int = field(default=0, repr=False)
    _anchor_model: str = field(default="", repr=False)
    _anchor_provider: str = field(default="", repr=False)
    _anchor_window_tokens: int = field(default=0, repr=False)
    _anchor_raw_units: int | None = field(default=None, repr=False)
    _anchor_replay_thinking: bool | None = field(default=None, repr=False)
    _anchor_breakdown: tuple[int, int, int, int] | None = field(default=None, repr=False)
    # 估算单位总量的增量缓存。按「列表身份 + 已计入条数」校验：直接整体替换
    # history（加载旧档案、压缩）时自动失效重算，append 时只加新消息这一条。
    # 冷启动扫一遍长历史要 100~3000 ms，切换会话时这一次不能落在 GUI 线程上。
    _units: int = field(default=0, repr=False, compare=False)
    _units_count: int = field(default=0, repr=False, compare=False)
    _units_list: int = field(default=0, repr=False, compare=False)
    # 值为 `(message, 单位, 块口径拆分)`：拆分供 unit_breakdown() 复用同一条缓存，
    # 不必为构成弹层再解析一遍正文与工具参数。投影消息的拆分也算出来（同一遍历）。
    _unit_by_id: dict[int, tuple[Message, int, tuple[int, int, int, int]]] = field(default_factory=dict, repr=False, compare=False)
    _extra_unit_by_id: dict[int, tuple[Message, int, tuple[int, int, int, int]]] = field(default_factory=dict, repr=False, compare=False)
    _breakdown_cache: tuple[int, int, int, tuple[int, int, int, int]] | None = field(default=None, repr=False, compare=False)
    _feature_cache: tuple[int, int, int, tuple[str, ...], bool] | None = field(default=None, repr=False, compare=False)
    # 本会话累计实测用量 `(输入, 输出, 缓存读, 缓存写)`，随档案落盘。
    # 上下文卡片底部的「缓存复用 / 非缓存输入」只有服务端上报才有，本地算不出来：
    # 以前它只活在窗口内存里，重开一个旧会话就归零，卡片会少掉整块缓存区。
    usage: tuple[int, int, int, int] = field(default=(0, 0, 0, 0), repr=False, compare=False)
    #: 最近一次请求对应的单步非缓存输入 token；与 cache_read 配对供上下文卡片
    #: 展示「本步新增输入」，避免和跨轮累加的 usage[0] 混淆。
    last_input_tokens: int | None = field(default=None, repr=False, compare=False)
    #: 本会话真正生效过的压缩次数（摘要替换了历史才算一次）。
    #: 上下文卡片标题右侧的「已压缩 N 次」读它；自动与手动压缩都计数，
    #: 压缩失败、或压缩结果没变小而放弃的不算。随会话旁挂统计落盘。
    compactions: int = field(default=0, repr=False, compare=False)
    #: 单调递增的历史版本号：用于 L4 压缩提交前的并发变更检测。
    version: int = field(default=0, repr=False, compare=False)
    #: 最近一次持久化回调（on_append/on_replace/on_patch）抛出的未恢复异常。
    persistence_error: Exception | None = field(default=None, init=False, repr=False, compare=False)
    instance_id: int = field(default_factory=_CONVERSATION_IDS.__next__, init=False, repr=False, compare=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)

    @classmethod
    def from_messages(cls, messages: list[Message], on_append=None, on_replace=None) -> "Conversation":
        return cls(history=deepcopy(list(messages)), on_append=on_append, on_replace=on_replace)

    def add_user(self, text: str, images: list[ImageBlock] | None = None, *, attachment_context: str = "",
                 turn_status: str = "", steering_id: str = "") -> None:
        self._append(Message(role="user", content=text, images=list(images or []),
                             attachment_context=attachment_context, turn_status=turn_status, steering_id=steering_id))

    def add_team_notification(self, text: str) -> None:
        """保存队员数据，正文留空以免作为用户原话参与约束和记忆提取。"""
        self.add_user("", attachment_context=text, turn_status="team_notification")

    def _notify(self, callback, value) -> None:
        if callback is not None:
            try:
                # Internal persistence listeners (SessionController / Writer) only read
                # messages to serialize JSON; shallow-copying lists isolates container edits
                # without deep-copying multi-megabyte histories on every compaction/append.
                callback(list(value) if isinstance(value, list) else value)
                if callback is self.on_replace:
                    self.persistence_error = None
            except Exception as exc:
                self.persistence_error = exc
                logging.getLogger(__name__).warning("会话持久化失败", exc_info=True)

    def _append(self, message: Message) -> None:
        if message.created_at is None:
            message.created_at = time.time()
        with self._lock:
            # Persist under _lock so concurrent replace_messages / compare_and_replace
            # cannot snapshot history without `message` and overwrite disk after on_append.
            self._notify(self.on_append, message)
            if self._units_list == id(self.history) and self._units_count == len(self.history):
                msg_units, breakdown = _message_units_detailed(message)
                self._units += msg_units
                self._units_count += 1
                self._unit_by_id[id(message)] = (message, msg_units, breakdown)
                if self._breakdown_cache is not None and self._breakdown_cache[0] == id(self.history) and self._breakdown_cache[1] == len(self.history) and self._breakdown_cache[2] == self.version:
                    prev_b = self._breakdown_cache[3]
                    new_b = (
                        prev_b[0] + breakdown[0],
                        prev_b[1] + breakdown[1],
                        prev_b[2] + breakdown[2],
                        prev_b[3] + breakdown[3],
                    )
                else:
                    new_b = None
            else:
                new_b = None
            prev_feat = self._feature_cache
            if prev_feat is not None and prev_feat[0] == id(self.history) and prev_feat[1] == len(self.history) and prev_feat[2] == self.version:
                names = list(prev_feat[3])
                seen = set(names)
                for call in message.tool_uses:
                    if call.name and call.name not in seen:
                        seen.add(call.name)
                        names.append(call.name)
                has_img = prev_feat[4] or any(getattr(r, "image", None) is not None for r in message.tool_results)
                feat_update: tuple[tuple[str, ...], bool] | None = (tuple(names), has_img)
            else:
                feat_update = None
            self.history.append(message)
            self.version += 1
            if new_b is not None:
                self._breakdown_cache = (id(self.history), len(self.history), self.version, new_b)
            else:
                self._breakdown_cache = None
            if feat_update is not None:
                self._feature_cache = (id(self.history), len(self.history), self.version, feat_update[0], feat_update[1])
            else:
                self._feature_cache = None

    def units(self) -> int:
        """全历史的估算单位总量；一次全量扫描后随 append 增量维护。

        上下文环、轮次预算都读这里。没有缓存时（刚读入档案）这次扫描照常发生，
        但调用方可以把它放在后台线程（见 desktop_conversations 的加载器），
        避免切到长会话时在 GUI 线程上重扫几十 MB 正文。
        """
        with self._lock:
            history = self.history
            if self._units_list != id(history) or self._units_count != len(history):
                by_id: dict[int, tuple[Message, int, tuple[int, int, int, int]]] = {}
                total = 0
                b0 = b1 = b2 = b3 = 0
                for m in history:
                    u, breakdown = _message_units_detailed(m)
                    total += u
                    b0 += breakdown[0]
                    b1 += breakdown[1]
                    b2 += breakdown[2]
                    b3 += breakdown[3]
                    by_id[id(m)] = (m, u, breakdown)
                self._units = total
                self._unit_by_id = by_id
                self._units_list = id(history)
                self._units_count = len(history)
                self._breakdown_cache = (id(history), len(history), self.version, (b0, b1, b2, b3))
            return self._units

    def _hydrate_unit_cache(self, entries: list[tuple[int, tuple[int, int, int, int]]]) -> bool:
        """Restore precomputed per-message unit estimates loaded from disk cache."""
        with self._lock:
            history = self.history
            if len(entries) != len(history):
                return False
            by_id: dict[int, tuple[Message, int, tuple[int, int, int, int]]] = {}
            total = 0
            b0 = b1 = b2 = b3 = 0
            for m, (u, breakdown) in zip(history, entries):
                total += u
                b0 += breakdown[0]
                b1 += breakdown[1]
                b2 += breakdown[2]
                b3 += breakdown[3]
                by_id[id(m)] = (m, u, breakdown)
            self._units = total
            self._unit_by_id = by_id
            self._units_list = id(history)
            self._units_count = len(history)
            self._breakdown_cache = (id(history), len(history), self.version, (b0, b1, b2, b3))
            return True

    def _export_unit_cache(self, expected: list[Message] | None = None) -> list[list[int]] | None:
        """Export compact per-message unit & breakdown entries when cache matches current history."""
        with self._lock:
            history = self.history
            if self._units_list != id(history) or self._units_count != len(history):
                return None
            if expected is not None and len(expected) != len(history):
                return None
            out: list[list[int]] = []
            by_id = self._unit_by_id
            for i, m in enumerate(history):
                if expected is not None and expected[i] is not m:
                    return None
                entry = by_id.get(id(m))
                if entry is None or entry[0] is not m:
                    return None
                u, (b0, b1, b2, b3) = entry[1], entry[2]
                out.append([u, b0, b1, b2, b3])
            return out

    def _history_features(self) -> tuple[tuple[str, ...], bool]:
        """Cached `(tool_names_in_order, has_tool_result_images)` across current history."""
        with self._lock:
            history = self.history
            cached = self._feature_cache
            if cached is not None and cached[0] == id(history) and cached[1] == len(history) and cached[2] == self.version:
                return cached[3], cached[4]
            names: list[str] = []
            seen: set[str] = set()
            has_img = False
            for m in history:
                for call in m.tool_uses:
                    if call.name and call.name not in seen:
                        seen.add(call.name)
                        names.append(call.name)
                if not has_img and m.tool_results:
                    for res in m.tool_results:
                        if getattr(res, "image", None) is not None:
                            has_img = True
                            break
            result_names = tuple(names)
            self._feature_cache = (id(history), len(history), self.version, result_names, has_img)
            return result_names, has_img

    def unit_breakdown(self) -> tuple[int, int, int, int]:
        """全历史的四类估算单位 `(text, thinking, tool, attach)`，口径同 units()。

        上下文弹层的构成拆分用。直接复用 units() 维护的每消息缓存：
        units() 扫过的历史这里只做加法，不再重复解析正文与工具参数；
        缓存缺失的消息（理论上是 Warm 期被原地换过的对象）当场按块口径补算。
        """
        with self._lock:
            history = self.history
            if self._units_list != id(history) or self._units_count != len(history):
                self.units()
            cached = self._breakdown_cache
            if cached is not None and cached[0] == id(history) and cached[1] == len(history) and cached[2] == self.version:
                return cached[3]
            text = thinking = tool = attach = 0
            for m in history:
                entry = self._unit_by_id.get(id(m))
                if entry is not None and entry[0] is m:
                    breakdown = entry[2]
                else:
                    breakdown = _block_breakdown(m)
                b_text, b_thinking, b_tool, b_attach = breakdown
                text += b_text
                thinking += b_thinking
                tool += b_tool
                attach += b_attach
            result = (text, thinking, tool, attach)
            self._breakdown_cache = (id(history), len(history), self.version, result)
            return result

    def _sum_units(self, messages: list[Message], *, replay_thinking: bool | None = None,
                   parts: list[int] | None = None) -> int:
        """按消息对象身份复用增量缓存，避免投影列表（大部分消息与历史共享）每轮全量重算。"""
        from .llm.serialization import old_thinking_cutoff

        cutoff = old_thinking_cutoff(messages) if replay_thinking else 0
        with self._lock:
            self.units()
            by_id = self._unit_by_id
            extra = self._extra_unit_by_id
            total = 0
            for idx, m in enumerate(messages):
                key = id(m)
                entry = by_id.get(key)
                if entry is None or entry[0] is not m:
                    entry = extra.get(key)
                if entry is None or entry[0] is not m:
                    u, breakdown = _message_units_detailed(m)
                    while len(extra) >= 1024:
                        extra.pop(next(iter(extra)))
                    entry = extra[key] = (m, u, breakdown)
                text, thinking, tool, attach = entry[2]
                if replay_thinking is None:
                    total += entry[1]
                else:
                    # Chat Completions sends neither Responses items nor signatures,
                    # and strips reasoning_content from completed turns above threshold.
                    if not replay_thinking or m.role != 'assistant' or idx < cutoff:
                        thinking = 0
                    elif thinking:
                        thinking -= sum(text_units(b.signature) for b in m.thinking_blocks if b.signature)
                    total += text + tool + attach + thinking
                if parts is not None:
                    parts[0] += text
                    parts[1] += thinking
                    parts[2] += tool
                    parts[3] += attach
            return total

    def add_assistant(
        self,
        text: str,
        tool_uses: list[ToolUseBlock] | None = None,
        thinking_blocks: list[ThinkingBlock] | None = None,
        response_items: list[dict] | None = None,
        turn_status: str = "",
        turn_error: str = "",
        completion_report: dict | None = None,
        execution_id: str = "",
    ) -> None:
        """追加 assistant 回复。thinking_blocks 带签名随历史保存，
        下一轮请求原样回传（anthropic 协议的篡改校验需要它）。"""
        self._append(
            Message(
                role="assistant",
                content=text,
                tool_uses=tool_uses or [],
                thinking_blocks=thinking_blocks or [],
                response_items=response_items or [],
                turn_status=turn_status,
                turn_error=turn_error,
                completion_report=completion_report or {},
                execution_id=execution_id,
            )
        )

    def add_tool_result(self, tool_use_id: str, content: str, is_error: bool = False) -> None:
        """把工具执行结果作为 user 消息追加。

        API 视角：你发给模型的一切都归 user——发成 assistant 会被
        "roles must alternate" 直接拒绝。工具执行器从这里追加结果。
        """
        result = ToolResultBlock(tool_use_id=tool_use_id, content=content, is_error=is_error)
        self._append(
            Message(role="user", content="", tool_results=[result])
        )

    def add_tool_results(self, results: list[ToolResultBlock]) -> None:
        """同一 assistant 的所有工具结果放在一条内部消息，协议层负责转换。"""
        self._append(Message(role="user", content="", tool_results=list(results)))

    def usage_anchor(self) -> UsageAnchor:
        with self._lock:
            return UsageAnchor(self._anchor_input_tokens, self._anchor_units, self._anchor_overhead_tokens,
                               self._anchor_model, self._anchor_provider, self._anchor_window_tokens,
                               self._anchor_raw_units, self._anchor_replay_thinking, self._anchor_breakdown)

    def restore_usage_anchor(self, anchor: UsageAnchor) -> None:
        with self._lock:
            self._anchor_input_tokens = anchor.input_tokens
            self._anchor_units = anchor.units
            self._anchor_overhead_tokens = anchor.overhead
            self._anchor_model = anchor.model
            self._anchor_provider = anchor.provider
            self._anchor_window_tokens = anchor.window
            self._anchor_raw_units = anchor.raw_units
            self._anchor_replay_thinking = anchor.replay_thinking
            self._anchor_breakdown = anchor.breakdown

    def seed_usage_window(self, window_tokens: int, model: str = "", provider: str = "") -> None:
        """An estimate can seed an empty context but cannot replace measured usage."""
        with self._lock:
            if self._anchor_input_tokens is None:
                self._anchor_model = str(model or "")
                self._anchor_provider = str(provider or "")
                self._anchor_window_tokens = max(0, int(window_tokens or 0))

    def update_usage(
        self,
        input_tokens: int,
        output_tokens: int = 0,
        cache_read: int = 0,
        cache_creation: int = 0,
        *,
        input_includes_cache: bool = False,
        messages: list[Message] | None = None,
        request_overhead_tokens: int = 0,
        model: str = "",
        provider: str = "",
        window_tokens: int = 0,
        replay_thinking: bool | None = None,
    ) -> None:
        """保存上一轮完整 usage，作为下一轮估算锚点。

        input_includes_cache 用来去掉重复计数：Anthropic 的 input_tokens 不含缓存，
        OpenAI 的 prompt_tokens 已含 cached_tokens，两者相加的口径必须对齐。
        """
        parts = [0, 0, 0, 0]
        units = self._sum_units(self.history if messages is None else messages,
                                replay_thinking=replay_thinking, parts=parts)
        self.restore_usage_anchor(UsageAnchor(
            input_tokens + output_tokens + (0 if input_includes_cache else cache_read + cache_creation),
            units,
            request_overhead_tokens, str(model or "").strip(), str(provider or "").strip(),
            max(0, int(window_tokens or 0)), self.units(), replay_thinking,
            (parts[0], parts[1], parts[2], parts[3]),
        ))

    def anchor_matches(self, model: str = "", provider: str = "") -> bool:
        """判断当前会话锚点（含磁盘恢复的会话模型）是否与目标模型一致。"""
        with self._lock:
            anchor_model = str(self._anchor_model or "").strip().lower()
            anchor_provider = str(self._anchor_provider or "").strip().lower()
        target_model = str(model or "").strip().lower()
        if not anchor_model or not target_model:
            return True
        if anchor_model != target_model:
            return False
        target_provider = str(provider or "").strip().lower()
        if anchor_provider and target_provider and anchor_provider != target_provider:
            return False
        return True

    def estimate_tokens(self, messages: list[Message] | None = None, *, overhead_tokens: int | None = None,
                        replay_thinking: bool | None = None,
                        identity: tuple[str, str] | None = None) -> int:
        """按真实 usage 锚点和估算单位变化推算当前请求的上下文量。"""
        units = (self.units() if messages is None
                 else self._sum_units(messages, replay_thinking=replay_thinking))
        with self._lock:
            anchor_units = self._anchor_units
            anchor_raw_units = self._anchor_raw_units
            anchor_replay_thinking = self._anchor_replay_thinking
            anchor_input_tokens = self._anchor_input_tokens
            anchor_overhead = self._anchor_overhead_tokens
        # Do not add offloaded payloads back to an idle meter. Actual requests
        # compare projected units and only reuse a matching protocol baseline.
        baseline = anchor_units
        if messages is None and anchor_raw_units is not None:
            baseline = anchor_raw_units
        # Both chat modes count exactly the reasoning they replay. When tools
        # switch, the delta therefore adds/removes reasoning once while keeping
        # the measured correction for shared text. Never borrow it across models.
        mode_changed = identity is not None and anchor_replay_thinking != replay_thinking
        incompatible = identity is not None and (
            not self.anchor_matches(*identity)
            or (mode_changed and (anchor_replay_thinking is None or replay_thinking is None))
        )
        if anchor_input_tokens is None or incompatible:
            estimate = units
            previous_overhead = 0
        else:
            estimate = anchor_input_tokens + (units - baseline)
            previous_overhead = anchor_overhead
            if mode_changed:
                # A negative residual from a long thinking span must not erase
                # the much shorter visible conversation on a closing request.
                estimate = max(estimate, units + previous_overhead)
        if overhead_tokens is not None:
            estimate += overhead_tokens - previous_overhead
        return max(0, estimate)

    def messages(self) -> list[Message]:
        """返回列表浅拷贝；块仍共享，改写请求必须先深拷贝。"""
        with self._lock:
            return list(self.history)

    def replace_messages(self, messages: list[Message], *, persisted: bool = False) -> None:
        """用压缩后的历史替换当前历史，并清空旧 usage 锚点。"""
        with self._lock:
            if not persisted:
                self._notify(self.on_replace, messages)
            self.history = deepcopy(messages)
            # 换上一份新历史时增量计数必然失效，于是**下一次**读用量会重扫一遍全历史。
            # 而这"下一次"通常就是压缩刚结束时上下文环在 GUI 线程上刷新那一次——压缩
            # 恰好只在上下文快满时发生，正是最不该额外卡一下的时刻。就地称一遍：
            # 调用方（压缩、删掉最后一轮）本来就不是绘制路径，代价也从那条路径上消失了。
            by_id: dict[int, tuple[Message, int, tuple[int, int, int, int]]] = {}
            total = 0
            b0 = b1 = b2 = b3 = 0
            for m in self.history:
                u, breakdown = _message_units_detailed(m)
                total += u
                b0 += breakdown[0]
                b1 += breakdown[1]
                b2 += breakdown[2]
                b3 += breakdown[3]
                by_id[id(m)] = (m, u, breakdown)
            self._units = total
            self._unit_by_id = by_id
            self._extra_unit_by_id.clear()
            self._units_list = id(self.history)
            self._units_count = len(self.history)
            self._anchor_input_tokens = None
            self._anchor_units = 0
            self._anchor_overhead_tokens = 0
            self._anchor_model = ""
            self._anchor_provider = ""
            self._anchor_window_tokens = 0
            self._anchor_raw_units = None
            self._anchor_replay_thinking = None
            self._anchor_breakdown = None
            self.version += 1
            self._breakdown_cache = (id(self.history), len(self.history), self.version, (b0, b1, b2, b3))
            self._feature_cache = None

    def compare_and_replace(self, messages: list[Message], *, expected_version: int) -> bool:
        """仅当版本号未变化时原子替换历史，防止压缩期间并发新增消息被覆盖。"""
        with self._lock:
            if self.version != expected_version:
                return False
            self.replace_messages(messages)
            return True

    def patch_message(self, index: int, **changes) -> None:
        """原地替换单条消息字段（如末尾状态/验收摘要），保留其余前缀对象标识与缓存。"""
        from dataclasses import replace

        with self._lock:
            old = self.history[index]
            new = replace(old, **changes)
            metadata_only = changes.keys() <= {"turn_status", "turn_error", "completion_report", "execution_id"}
            if self.on_patch and metadata_only:
                self._notify(self.on_patch, (index % len(self.history), len(self.history), old.role, changes))
            else:
                patched = list(self.history)
                patched[index] = new
                self._notify(self.on_replace, patched)
            was_warm = self._units_list == id(self.history) and self._units_count == len(self.history)
            self.history[index] = new
            old_entry = self._unit_by_id.pop(id(old), None)
            if was_warm and old_entry is not None and old_entry[0] is old:
                new_u, new_breakdown = old_entry[1:] if metadata_only else _message_units_detailed(new)
                self._unit_by_id[id(new)] = (new, new_u, new_breakdown)
                self._units += new_u - old_entry[1]
            else:
                self._units_list = 0
            self.version += 1
            self._breakdown_cache = None
            self._feature_cache = None
