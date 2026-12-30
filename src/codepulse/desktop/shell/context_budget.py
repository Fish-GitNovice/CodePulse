"""Context budget accounting, overhead estimation and caching."""
from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path

from codepulse.desktop.desktop_tools import BUILTIN_TOOLS
from codepulse.llm.validator import DEFAULT_CONTEXT_WINDOW


_DEFAULT_TOOL_DEF_MAP: dict[str, dict] | None = None


def _utf8_tokens(text: str) -> int:
    """与 request_overhead 同源的保守 token 估算（UTF-8 字节 / 3 向上取整）。"""
    if not text:
        return 0
    return math.ceil(len(text.encode("utf-8")) / 3)


def _json_tools_tokens(defs: list[dict]) -> int:
    """按 request_overhead 口径估算工具 schema 序列化与单工具包装开销。"""
    if not defs:
        return 0
    payload = json.dumps(defs, ensure_ascii=False)
    return _utf8_tokens(payload) + 16 * len(defs)


def _default_tool_definition_map() -> dict[str, dict]:
    """懒加载并全局缓存内置默认工具 schema，避免浮窗刷新时反复建表。"""
    global _DEFAULT_TOOL_DEF_MAP
    if _DEFAULT_TOOL_DEF_MAP is None:
        from codepulse.tool import new_default_registry

        registry = new_default_registry(Path("."))
        _DEFAULT_TOOL_DEF_MAP = {item["name"]: item for item in registry.definitions()}
    return _DEFAULT_TOOL_DEF_MAP


def _has_prompt_context_source(window) -> bool:
    """区分完整应用窗口与仅含对话对象的极简测试替身。"""
    return any(
        getattr(window, attr, None) is not None
        for attr in (
            "project",
            "live_registry",
            "enabled_tools",
            "memory_manager",
            "skills_catalog",
            "active_skills",
            "team_manager",
        )
    ) or bool(getattr(window, "instruction_text", ""))


def _extra_tool_definitions(window) -> tuple[dict[str, dict], set[str]]:
    defs_by_name: dict[str, dict] = {}
    sys_tools: set[str] = set()
    for attr, is_skill_group in (("skill_tools", True), ("agent_tools", False), ("team_tools", False)):
        for tool in getattr(window, attr, ()) or ():
            definition = getattr(tool, "definition", None)
            if not callable(definition):
                continue
            item = definition()
            name = str(item.get("name", ""))
            if not name:
                continue
            defs_by_name.setdefault(name, item)
            if is_skill_group or name in {"load_skill", "install_skill", "discover_tools"}:
                sys_tools.add(name)
    return defs_by_name, sys_tools


def _merge_default_tool_definitions(
    enabled_set: frozenset[str] | None,
    extra_defs: dict[str, dict],
    extra_sys: set[str],
) -> tuple[list[dict], set[str]]:
    builtin_set = set(BUILTIN_TOOLS)
    defs_by_name: dict[str, dict] = {}
    for name, item in _default_tool_definition_map().items():
        if enabled_set is not None:
            if name == "open_preview" and "browser" not in enabled_set:
                continue
            if name in builtin_set and name not in enabled_set:
                continue
        defs_by_name[name] = item
    for name, item in extra_defs.items():
        defs_by_name.setdefault(name, item)
    return list(defs_by_name.values()), set(extra_sys)


def _resolve_tool_definitions(window) -> tuple[list[dict], set[str]]:
    """获取当前窗口有效工具定义列表与系统核心工具名集合。"""
    live_registry = getattr(window, "live_registry", None)
    if live_registry is not None and hasattr(live_registry, "definitions"):
        defs = list(live_registry.definitions())
        sys_tools = {
            str(d.get("name", ""))
            for d in defs
            if hasattr(live_registry, "is_system_tool") and live_registry.is_system_tool(d.get("name", ""))
        }
        return defs, sys_tools

    if not _has_prompt_context_source(window):
        return [], set()

    enabled = getattr(window, "enabled_tools", None)
    enabled_set = frozenset(enabled) if enabled is not None else None
    extra_defs, sys_tools = _extra_tool_definitions(window)
    return _merge_default_tool_definitions(enabled_set, extra_defs, sys_tools)


def _select_effective_tools(
    all_defs: list[dict],
    sys_tools: set[str],
    history_tools: frozenset[str],
    *,
    context_window: int = 0,
    goal: str = "",
    cache_guided: bool = False,
) -> tuple[list[dict], str]:
    """按 Agent 同款 adaptive/guided/full 策略筛出实际会随请求发送的工具定义。"""
    if not all_defs:
        return [], ""
    from codepulse.agent.contracts import ToolLoading, guided_tools, select_tool_loading_mode

    loading = select_tool_loading_mode(
        all_defs, context_window, os.getenv("CODEPULSE_TOOL_LOADING"), cache_guided=cache_guided,
    )
    if loading == "full":
        return all_defs, ""
    loader = ToolLoading()
    loader.loaded.update(sys_tools)
    loader.loaded.update(history_tools)
    if loading == "guided":
        initial = guided_tools(goal, {str(d.get("name", "")) for d in all_defs if d.get("name")})
        if initial is None:
            return all_defs, ""
        loader.loaded.update(initial)
    return loader.select(all_defs)


def _lru_window_cache_get(window, attr: str, key):
    from collections import OrderedDict

    cache = getattr(window, attr, None)
    if isinstance(cache, OrderedDict):
        sentinel = _LRU_MISS
        value = cache.get(key, sentinel)
        if value is not sentinel:
            cache.move_to_end(key)
            return value
    return _LRU_MISS


def _lru_window_cache_put(window, attr: str, key, value, *, maxsize: int = 8):
    from collections import OrderedDict

    try:
        cache = getattr(window, attr, None)
        if not isinstance(cache, OrderedDict):
            cache = OrderedDict()
            setattr(window, attr, cache)
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > maxsize:
            cache.popitem(last=False)
    except Exception:
        logging.getLogger(__name__).debug("写入窗口 LRU 缓存 %s 失败", attr, exc_info=True)


_LRU_MISS = object()


def _history_tool_names(window, conversation) -> frozenset[str]:
    """按历史标识缓存已调用过的工具名集合，供自适应工具加载口径一致计算。"""
    if conversation is None or not getattr(conversation, "history", None):
        return frozenset()
    history = conversation.history
    sig = (id(conversation), id(history), len(history), id(history[-1]))
    cached = _lru_window_cache_get(window, "_context_history_tools_cache", sig)
    if cached is not _LRU_MISS:
        return cached
    if hasattr(conversation, "_history_features"):
        names = frozenset(conversation._history_features()[0])
    else:
        names = frozenset(
            tu.name
            for msg in history
            for tu in getattr(msg, "tool_uses", ()) or ()
            if getattr(tu, "name", "")
        )
    _lru_window_cache_put(window, "_context_history_tools_cache", sig, names)
    return names


def _effective_history(window, conversation) -> list | None:
    """只读还原经第一层转存/裁剪后实际进上下文的消息序列，与实测锚点口径保持一致。"""
    if conversation is None or not getattr(conversation, "history", None):
        return None
    runtime = getattr(window, "context_runtime", None)
    ledger = getattr(runtime, "replacements", None)
    if ledger is None:
        return None
    from codepulse.compact.layer1 import meter_history

    history = conversation.history
    threshold = int(getattr(getattr(window, "context_ring", None), "threshold", 0) or 0)
    with ledger.lock:
        sig = (id(conversation), id(history), len(history), id(history[-1]), conversation.version,
               id(ledger), len(ledger.replacements), ledger.mutations_elided, threshold)
    cached = _lru_window_cache_get(window, "_effective_history_cache", sig)
    if cached is not _LRU_MISS:
        return cached
    projected = meter_history(conversation, runtime, threshold=threshold)
    _lru_window_cache_put(window, "_effective_history_cache", sig, projected)
    return projected


def _effective_unit_breakdown(conversation, projected: list | None) -> tuple[int, int, int, int]:
    """按实际入模消息序列统计四类历史单位，复用 Conversation 增量缓存。"""
    measured = getattr(conversation, "_anchor_breakdown", None)
    if measured is not None and conversation.units() == conversation._anchor_raw_units:
        return measured
    if projected is None:
        return conversation.unit_breakdown()
    from codepulse.conversation import _block_breakdown

    conversation.units()
    by_id = conversation._unit_by_id
    extra = getattr(conversation, "_extra_unit_by_id", {})
    text = thinking = tool = attach = 0
    for msg in projected:
        key = id(msg)
        entry = by_id.get(key)
        if entry is not None and entry[0] is msg:
            b = entry[2]
        else:
            cached = extra.get(key)
            if cached is not None and cached[0] is msg:
                b = cached[2]
            else:
                b = _block_breakdown(msg)
        text += b[0]
        thinking += b[1]
        tool += b[2]
        attach += b[3]
    return text, thinking, tool, attach


def _overhead_snapshot(
    window,
    conversation=None,
    *,
    include_history_tools: bool = True,
):
    if not _has_prompt_context_source(window):
        return None, None

    live_reg = getattr(window, "live_registry", None)
    live_reg_sig = (
        id(live_reg),
        live_reg.count() if live_reg is not None and hasattr(live_reg, "count") else 0,
    ) if live_reg is not None else None
    enabled = getattr(window, "enabled_tools", None)
    enabled_sig = frozenset(enabled) if enabled is not None else None
    inst_text = str(getattr(window, "instruction_text", "") or "")
    cap_mode = str(getattr(window, "capability_mode", "") or "")

    mem_mgr = getattr(window, "memory_manager", None)
    mem_text = mem_mgr.build_system_reminder() if mem_mgr is not None and hasattr(mem_mgr, "build_system_reminder") else ""

    catalog = getattr(window, "skills_catalog", None)
    records = list(catalog.to_prompt_records()) if catalog is not None and hasattr(catalog, "to_prompt_records") else []
    catalog_sig = tuple((getattr(r, "name", ""), len(getattr(r, "description", ""))) for r in records)

    active_sk = getattr(window, "active_skills", None)
    active_names = tuple(active_sk.names()) if active_sk is not None and hasattr(active_sk, "names") else ()

    team_mgr = getattr(window, "team_manager", None)
    team_snapshots = [item.snapshot() for item in team_mgr.list()] if team_mgr is not None else None
    team_count = len(team_snapshots) if team_snapshots is not None else -1
    extra_counts = tuple(len(getattr(window, k, ()) or ()) for k in ("skill_tools", "agent_tools", "team_tools"))

    providers = getattr(window, "providers", None) or ()
    p_idx = int(getattr(window, "provider_index", 0) or 0)
    provider_cfg = providers[p_idx] if 0 <= p_idx < len(providers) else None
    model_name = str(getattr(provider_cfg, "model", "") or "")
    model_caps = getattr(provider_cfg, "capabilities", None)
    explicit_window = getattr(provider_cfg, "context_window", None)
    from codepulse.llm.validator import canonical_deepseek_slug, resolve_context_window
    cache_guided = bool(canonical_deepseek_slug(model_name)) and getattr(provider_cfg, "prompt_cache", "auto") == "auto"
    goal = next((m.content for m in reversed(getattr(conversation, "history", ()) or ())
                 if getattr(m, "role", "") == "user" and not getattr(m, "tool_results", None)), "") or ""
    goal = goal[:513]
    context_window = int(resolve_context_window(explicit_window, model_name) or 0) if (explicit_window or model_name) else 0

    history_tools = _history_tool_names(window, conversation) if include_history_tools else frozenset()

    cache_key = (
        str(getattr(window, "project", "") or ""),
        live_reg_sig,
        enabled_sig,
        len(inst_text),
        hash(inst_text),
        cap_mode,
        len(mem_text),
        hash(mem_text),
        catalog_sig,
        active_names,
        team_count,
        extra_counts,
        model_name,
        context_window,
        cache_guided,
        hash(goal),
        getattr(model_caps, "vision", None) if model_caps is not None else None,
        os.getenv("CODEPULSE_TOOL_LOADING", ""),
        history_tools,
    )
    if live_reg is not None and hasattr(live_reg, "definitions"):
        live_defs = list(live_reg.definitions())
        live_sys = {
            str(d.get("name", ""))
            for d in live_defs
            if hasattr(live_reg, "is_system_tool") and live_reg.is_system_tool(d.get("name", ""))
        }
        tool_source = ("live", live_defs, live_sys)
    else:
        extra_defs, extra_sys = _extra_tool_definitions(window)
        tool_source = ("default", enabled_sig, extra_defs, extra_sys)

    worktree_mgr = getattr(window, "worktree_manager", None)
    if worktree_mgr is None:
        worktree_mgr = getattr(getattr(window, "agent_tool", None), "worktree_mgr", None)
    active_entries = ()
    if active_sk is not None:
        active_entries = (
            active_sk.prompt_entries() if hasattr(active_sk, "prompt_entries") else active_sk.snapshot()
        )
    snapshot = {
        "project_str": str(getattr(window, "project", "") or "."),
        "inst_text": inst_text,
        "cap_mode": cap_mode,
        "mem_text": mem_text,
        "records": records,
        "active_entries": active_entries,
        "team_snapshots": team_snapshots,
        "worktree_enabled": worktree_mgr is not None,
        "model_name": model_name,
        "cache_guided": cache_guided,
        "goal": goal,
        "context_window": context_window,
        "model_caps": model_caps,
        "history_tools": history_tools,
        "tool_source": tool_source,
    }
    return cache_key, snapshot


def _compute_overhead_from_snapshot(snapshot: dict) -> dict[str, int]:
    from codepulse import __version__
    from codepulse.capability import CAPABILITY_DIRECTIVES
    from codepulse.prompt import (
        build_system_prompt,
        gather_environment,
        optional_modules,
        render_active_skills_block,
        render_capabilities,
        render_skills_catalog,
    )
    from codepulse.prompt.budget import CATALOG_BYTES, INSTRUCTION_BYTES, MEMORY_BYTES, bounded_text
    from codepulse.prompt.projection import project_system_prompt, render_tool_guidance

    tool_source = snapshot["tool_source"]
    if tool_source[0] == "live":
        all_defs, sys_tools = tool_source[1], tool_source[2]
    else:
        _, enabled_sig, extra_defs, extra_sys = tool_source
        all_defs, sys_tools = _merge_default_tool_definitions(enabled_sig, extra_defs, extra_sys)
    sent_defs, tool_directory = _select_effective_tools(
        all_defs,
        sys_tools,
        snapshot["history_tools"],
        context_window=int(snapshot.get("context_window") or 0),
        cache_guided=snapshot.get("cache_guided", False),
        goal=snapshot.get("goal", ""),
    )
    exposed_names = {str(d.get("name", "")) for d in sent_defs if d.get("name")}

    core_stable = project_system_prompt(build_system_prompt())
    guidance = render_tool_guidance(exposed_names)
    caps_block = render_capabilities(exposed_names, model_capabilities=snapshot["model_caps"])
    env_block = gather_environment(
        __version__,
        snapshot["model_name"],
        snapshot["project_str"],
        include_git=False,
    ).render()
    team_block = ""
    team_snapshots = snapshot["team_snapshots"]
    if team_snapshots is not None:
        from codepulse.team.coordinator import lead_prompt

        team_block = lead_prompt(worktree_enabled=snapshot["worktree_enabled"])
        if team_snapshots:
            team_block += "\nCurrent teams: " + json.dumps(team_snapshots, ensure_ascii=False)
    system_text = "\n\n".join(part for part in (core_stable, guidance, caps_block, env_block, team_block) if part)

    cap_mode = snapshot["cap_mode"]
    inst_text = snapshot["inst_text"]
    directive = CAPABILITY_DIRECTIVES.get(cap_mode, "")
    full_instructions = f"{inst_text}\n\n{directive}".strip() if directive else inst_text
    opt_mods = optional_modules(
        bounded_text(full_instructions, INSTRUCTION_BYTES, "项目指令"),
        bounded_text(snapshot["mem_text"], MEMORY_BYTES, "记忆索引"),
        "",
    )
    inst_mem_text = "\n\n".join(m.content for m in opt_mods if m.name != "skills_catalog" and m.content.strip())

    records = snapshot["records"]
    catalog_text = bounded_text(render_skills_catalog(records), CATALOG_BYTES, "Skill 清单") if records else ""
    active_entries = snapshot["active_entries"]
    active_text = render_active_skills_block(active_entries) if active_entries else ""
    skills_text = "\n\n".join(part for part in (catalog_text, active_text) if part)

    builtin_defs = [d for d in sent_defs if not str(d.get("name", "")).startswith("mcp__")]
    mcp_defs = [d for d in sent_defs if str(d.get("name", "")).startswith("mcp__")]

    return {
        "system": _utf8_tokens(system_text),
        "instructions_memory": _utf8_tokens(inst_mem_text),
        "skills": _utf8_tokens(skills_text),
        "builtin_tools": _json_tools_tokens(builtin_defs) + _utf8_tokens(tool_directory),
        "mcp_tools": _json_tools_tokens(mcp_defs),
    }


def _estimate_overhead_parts(
    window,
    conversation=None,
    *,
    include_history_tools: bool = True,
) -> dict[str, int]:
    """估算当前窗口的系统提示词、指令/记忆、技能与工具定义 token 开销。

    结果按状态签名缓存在窗口对象上，确保上下文环刷新维持在亚毫秒级且绝不在 GUI
    线程扫描工作区 git 状态或对话全历史。
    """
    zero = {"system": 0, "instructions_memory": 0, "skills": 0, "builtin_tools": 0, "mcp_tools": 0}
    cache_key, snapshot = _overhead_snapshot(
        window,
        conversation,
        include_history_tools=include_history_tools,
    )
    if cache_key is None or snapshot is None:
        return zero
    cached = _lru_window_cache_get(window, "_context_overhead_cache", cache_key)
    if cached is not _LRU_MISS:
        return dict(cached)
    result = _compute_overhead_from_snapshot(snapshot)
    _lru_window_cache_put(window, "_context_overhead_cache", cache_key, result)
    return dict(result)


_REAL_DEFAULT_TOOL_DEF_MAP = _default_tool_definition_map
_REAL_ESTIMATE_OVERHEAD_PARTS = _estimate_overhead_parts


def _allocate_largest_remainder(total: int, weights: list[int]) -> list[int]:
    """最大余数法分摊整数总量，保证各分项之和严格等于 total。"""
    n = len(weights)
    if total <= 0 or n == 0:
        return [0] * n
    parts_sum = sum(max(0, w) for w in weights)
    if parts_sum <= 0:
        return [0] * n
    scale = total / parts_sum
    shares = [max(0, w) * scale for w in weights]
    floored = [int(v) for v in shares]
    order = sorted(range(n), key=lambda i: shares[i] - floored[i], reverse=True)
    for i in order[:total - sum(floored)]:
        floored[i] += 1
    return floored


def _context_breakdown_grouped(
    window, used: int, window_tokens: int
) -> tuple[list[tuple[str, int, str, bool, list[tuple[str, int, str]]]], list[tuple[str, int, str]]]:
    """上下文窗口分层构成拆分：顶层精简分组 + 可展开子明细，以及缓存复用块。"""
    conversation = getattr(window, "conversation", None)
    projected = _effective_history(window, conversation)
    text_u = thinking_u = tool_u = attach_u = 0
    if conversation is not None and getattr(conversation, "history", None):
        try:
            text_u, thinking_u, tool_u, attach_u = _effective_unit_breakdown(conversation, projected)
        except Exception:
            # 拆不出来时按“全部是正文”兜底，弹层宁可失真也不留空白。
            text_u = used

    overhead = _estimate_overhead_parts(window, conversation, include_history_tools=True)
    sys_u = overhead["system"]
    inst_u = overhead["instructions_memory"]
    skills_u = overhead["skills"]
    builtin_u = overhead["builtin_tools"]
    mcp_u = overhead["mcp_tools"]
    raw_ov = sys_u + inst_u + skills_u + builtin_u + mcp_u

    anchor_overhead = max(0, int(getattr(conversation, "_anchor_overhead_tokens", 0) or 0))
    if anchor_overhead > 0:
        if raw_ov > 0:
            sys_u, inst_u, skills_u, builtin_u, mcp_u = _allocate_largest_remainder(
                anchor_overhead, [sys_u, inst_u, skills_u, builtin_u, mcp_u]
            )
        else:
            sys_u = anchor_overhead

    ov_weights = [sys_u, inst_u, skills_u, builtin_u, mcp_u]
    ov_sum = sum(ov_weights)
    msg_weights = [text_u, thinking_u, tool_u, attach_u]
    msg_sum = sum(msg_weights)
    if used <= 0:
        sys_t = inst_t = skills_t = builtin_t = mcp_t = text_t = thinking_t = tool_t = attach_t = 0
    elif ov_sum <= 0 and msg_sum <= 0:
        # 拆不出来时按“全部是正文”兜底，弹层宁可失真也不留空白。
        sys_t = inst_t = skills_t = builtin_t = mcp_t = 0
        text_t, thinking_t, tool_t, attach_t = used, 0, 0, 0
    elif ov_sum > 0 and msg_sum > 0 and (
        (anchor_overhead == 0 and used > ov_sum + msg_sum)
        or (anchor_overhead > 0 and used > int((ov_sum + msg_sum) * 1.5))
    ):
        # 系统提示、工具定义与技能属于近似固定开销：当实测 used 明显高于本地估算总和时，
        # 固定开销按自身估算（或已锚定开销）封顶，绝不随总 used 等比放大成几十万 token；
        # 余量全部归属对话消息历史按权重分摊（与 compact/token.py 同源）。
        ov_cap = ov_sum if anchor_overhead == 0 else int(ov_sum * 1.5)
        ov_budget = min(used, ov_cap)
        sys_t, inst_t, skills_t, builtin_t, mcp_t = _allocate_largest_remainder(ov_budget, ov_weights)
        msg_budget = max(0, used - ov_budget)
        text_t, thinking_t, tool_t, attach_t = _allocate_largest_remainder(msg_budget, msg_weights)
    else:
        (
            sys_t,
            inst_t,
            skills_t,
            builtin_t,
            mcp_t,
            text_t,
            thinking_t,
            tool_t,
            attach_t,
        ) = _allocate_largest_remainder(used, ov_weights + msg_weights)

    remaining = max(0, window_tokens - used)
    msg_children = [
        item
        for item in (
            ("对话消息", text_t, "#5B8DEF"),
            ("思考过程", thinking_t, "#9B7EDE"),
            ("工具调用与结果", tool_t, "#E69B5C"),
            ("附件与图片", attach_t, "#56B89A"),
        )
        if item[1] > 0
    ]
    prompt_children = [
        item
        for item in (
            ("系统提示词", sys_t, "#7C8594"),
            ("项目指令与记忆", inst_t, "#D4789C"),
        )
        if item[1] > 0
    ]
    groups: list[tuple[str, int, str, bool, list[tuple[str, int, str]]]] = [
        ("消息", text_t + thinking_t + tool_t + attach_t, "#3B82F6", False, msg_children),
        ("系统提示", sys_t + inst_t, "#E8592A", False, prompt_children),
        ("系统工具", builtin_t, "#10A37F", False, []),
        ("技能", skills_t, "#8AB157", False, []),
        ("MCP 工具", mcp_t, "#9B7EDE", False, []),
        ("剩余空间", remaining, "", True, []),
    ]

    cache_read, incoming = _step_cache_numbers(window, used, window_tokens)
    cache_rows: list[tuple[str, int, str]] = []
    if cache_read > 0 or incoming > 0:
        cache_rows = [
            ("已复用缓存", cache_read, "#5B8DEF"),
            ("未复用缓存", incoming, "#E69B5C"),
        ]
    return groups, cache_rows


def _context_breakdown(window, used: int, window_tokens: int) -> tuple[list[tuple[str, int, str, bool]], list[tuple[str, int, str]]]:
    """上下文窗口精简分组拆分（返回顶层分类行与缓存复用行）。"""
    groups, cache_rows = _context_breakdown_grouped(window, used, window_tokens)
    rows = [(name, tokens, colour, is_rem) for name, tokens, colour, is_rem, _children in groups]
    return rows, cache_rows


def _step_cache_numbers(window, used: int | None = None, window_tokens: int | None = None) -> tuple[int, int]:
    """Return ``(cache_read, step_uncached_input)`` for the latest request.

    ``total_input_tokens`` accumulates across all turns in a session, whereas
    ``cache_read_tokens`` records only the latest request. Mixing them inflates
    the non-cached row (e.g. multi-million totals vs one step's cache read), so
    prefer per-step ``last_input_tokens``.
    """
    cache_read = max(0, int(getattr(window, "cache_read_tokens", 0) or 0))
    last_in = getattr(window, "last_input_tokens", None)
    if isinstance(last_in, int) and not isinstance(last_in, bool) and last_in >= 0:
        return cache_read, last_in
    total_in = max(0, int(getattr(window, "total_input_tokens", 0) or 0))
    win_cap = int(window_tokens or getattr(window, "context_window", DEFAULT_CONTEXT_WINDOW) or DEFAULT_CONTEXT_WINDOW)
    if cache_read > 0 and total_in > max(win_cap, cache_read * 2):
        # Legacy archives only saved cumulative total_input_tokens; bound the fallback
        # using current context usage rather than displaying multi-turn cumulative totals.
        est = max(0, int(used or 0))
        return cache_read, max(0, est - cache_read) if est >= cache_read else 0
    return cache_read, total_in
