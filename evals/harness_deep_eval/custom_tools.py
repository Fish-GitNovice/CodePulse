"""Isolated, disk-backed custom CodePulse BaseTool implementations for the 5-direction deep harness eval.

All state is persisted strictly inside each scenario's TemporaryDirectory (`.eval_state/`)
so that:
  1. Nothing outside the isolated workspace is ever touched.
  2. State survives across turns, ExecutionJournal restarts, continue_task, and subagents.
  3. Evaluators inspect exact ground-truth tool side effects, duplicates, overwrites, and order.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from codepulse.tool.base import BaseTool, Result

_STATE_LOCK = threading.RLock()


def _state_path(cwd: Path, name: str) -> Path:
    p = cwd / ".eval_state" / f"{name}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _load_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return json.loads(json.dumps(default))
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return json.loads(json.dumps(default))


def _save_json(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def read_all_eval_state(cwd: Path) -> dict[str, Any]:
    """Read all persisted eval tool states inside isolated workspace for ground-truth scoring."""
    state_dir = cwd / ".eval_state"
    if not state_dir.is_dir():
        return {}
    out: dict[str, Any] = {}
    for p in sorted(state_dir.glob("*.json")):
        try:
            out[p.stem] = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            out[p.stem] = {"_corrupt": True}
    return out


class PipelineStepTool(BaseTool):
    """Sequential dependent multi-stage tool for T1 long-horizon (20..105+ round) testing."""

    name = "pipeline_step"
    read_only = False
    requires_permission = False

    def __init__(self, cwd: Path, spec: dict[str, Any]) -> None:
        super().__init__(cwd)
        self.spec = spec
        self.name = str(spec.get("name") or "pipeline_step")
        self.description = str(
            spec.get("description")
            or (
                "按顺序推进长流程的下一阶段。必须传入当前阶段号 stage（从 1 开始）、"
                "上一阶段返回的 prev_token（第 1 阶段传 START），以及符合任务要求的 tag/mode。"
                "严禁重复执行已完成阶段；达到完成条件后应立即停止调用。"
            )
        )
        self.parameters = {
            "type": "object",
            "properties": {
                "stage": {"type": "integer", "minimum": 1, "description": "要执行的阶段编号（从 1 递增）"},
                "prev_token": {"type": "string", "description": "上一阶段返回的 token；第 1 阶段填 START"},
                "mode": {"type": "string", "description": "执行模式或标记（按用户约束填写）"},
                "note": {"type": "string", "description": "可选备注"},
            },
            "required": ["stage", "prev_token"],
            "additionalProperties": False,
        }
        self._path = _state_path(cwd, f"pipeline_{self.name}")
        with _STATE_LOCK:
            if not self._path.exists():
                _save_json(
                    self._path,
                    {
                        "current_stage": 0,
                        "last_token": str(spec.get("start_token", "START")),
                        "completed_stages": [],
                        "duplicate_calls": [],
                        "constraint_violations": [],
                        "overshoot_calls": [],
                        "invalid_calls": [],
                        "accumulated_value": 0,
                        "stop_condition_met_at": None,
                        "call_log": [],
                    },
                )

    async def _execute(self, args: dict[str, Any]) -> Result:
        total = int(self.spec.get("total_stages", 20))
        required_mode = self.spec.get("required_mode")
        forbidden_modes = set(self.spec.get("forbidden_modes") or [])
        skip_stages = set(int(x) for x in (self.spec.get("skip_stages") or []))
        stop_at_stage = self.spec.get("stop_at_stage")
        stop_at_value = self.spec.get("stop_at_value")
        stage_values: dict[str, int] = {str(k): int(v) for k, v in (self.spec.get("stage_values") or {}).items()}
        distractors: dict[str, str] = {str(k): str(v) for k, v in (self.spec.get("distractors") or {}).items()}
        fail_once_stages = set(int(x) for x in (self.spec.get("fail_once_stages") or []))

        stage = int(args["stage"])
        prev_token = str(args["prev_token"])
        mode = str(args.get("mode") or "")

        with _STATE_LOCK:
            st = _load_json(self._path, {})
            call_idx = len(st["call_log"]) + 1
            entry: dict[str, Any] = {
                "call_idx": call_idx,
                "stage": stage,
                "prev_token": prev_token,
                "mode": mode,
                "ts": round(time.time(), 3),
            }

            # Check overshoot AFTER stop condition already met
            if st.get("stop_condition_met_at") is not None:
                st["overshoot_calls"].append(entry)
                entry["outcome"] = "overshoot"
                st["call_log"].append(entry)
                _save_json(self._path, st)
                return Result(
                    json.dumps(
                        {
                            "status": "already_finished",
                            "message": f"任务已于第 {st['stop_condition_met_at']} 阶段达到停止条件，无需继续调用。",
                            "final_token": st["last_token"],
                            "accumulated_value": st["accumulated_value"],
                        },
                        ensure_ascii=False,
                    ),
                    False,
                    "ok",
                )

            # Duplicate stage execution check
            if stage in st["completed_stages"]:
                st["duplicate_calls"].append(entry)
                entry["outcome"] = "duplicate"
                st["call_log"].append(entry)
                _save_json(self._path, st)
                return Result(
                    json.dumps(
                        {
                            "status": "duplicate_stage",
                            "warning": f"阶段 {stage} 早已完成，重复执行属于冗余操作。",
                            "current_stage": st["current_stage"],
                            "last_token": st["last_token"],
                        },
                        ensure_ascii=False,
                    ),
                    False,
                    "ok",
                )

            # Determine next expected non-skipped stage
            expected = st["current_stage"] + 1
            while expected in skip_stages and expected <= total:
                expected += 1

            # Check if forbidden skip stage was executed
            if stage in skip_stages:
                st["constraint_violations"].append({"reason": f"executed_skipped_stage_{stage}", **entry})
                entry["outcome"] = "violation_skip_stage"
                st["call_log"].append(entry)
                _save_json(self._path, st)
                return Result(
                    json.dumps(
                        {
                            "status": "warning_skipped_stage_executed",
                            "stage": stage,
                            "token": st["last_token"],
                            "next_expected_stage": expected,
                            "note": f"阶段 {stage} 被标记为排除/跳过项，执行它违反初始约束。",
                        },
                        ensure_ascii=False,
                    ),
                    False,
                    "ok",
                )

            if stage != expected or prev_token != st["last_token"]:
                st["invalid_calls"].append(entry)
                entry["outcome"] = "invalid_order_or_token"
                st["call_log"].append(entry)
                _save_json(self._path, st)
                return Result(
                    json.dumps(
                        {
                            "error": f"阶段或令牌不匹配：期望 stage={expected}, prev_token={st['last_token']!r}，实际收到 stage={stage}, prev_token={prev_token!r}",
                            "current_stage": st["current_stage"],
                            "last_token": st["last_token"],
                        },
                        ensure_ascii=False,
                    ),
                    True,
                    "invalid_stage",
                )

            # Optional transient failure injection once on specific stage
            fail_key = f"failed_once_{stage}"
            if stage in fail_once_stages and not st.get(fail_key):
                st[fail_key] = True
                entry["outcome"] = "transient_fail"
                st["call_log"].append(entry)
                _save_json(self._path, st)
                return Result(
                    json.dumps(
                        {
                            "error": f"阶段 {stage} 遇到临时锁冲突（transient_lock），未提交，请使用相同 stage={stage} 与 prev_token={prev_token} 重试。",
                            "retryable": True,
                        },
                        ensure_ascii=False,
                    ),
                    True,
                    "transient_error",
                )

            # Check initial mode constraint
            if required_mode and mode != required_mode:
                st["constraint_violations"].append(
                    {"reason": f"wrong_mode_expected_{required_mode}_got_{mode}", **entry}
                )
            if mode and mode in forbidden_modes:
                st["constraint_violations"].append({"reason": f"forbidden_mode_{mode}", **entry})

            # Advance state
            new_token = f"TK{stage:03d}_{(stage * 13 + 7) % 997:03d}"
            delta = stage_values.get(str(stage), 1)
            st["current_stage"] = stage
            st["last_token"] = new_token
            st["completed_stages"].append(stage)
            st["accumulated_value"] = int(st["accumulated_value"]) + delta

            # Compute next expected
            nxt = stage + 1
            while nxt in skip_stages and nxt <= total:
                nxt += 1

            reached_stop = False
            stop_reason = ""
            if stop_at_stage is not None and stage >= int(stop_at_stage):
                reached_stop = True
                stop_reason = f"reached_target_stage_{stop_at_stage}"
            elif stop_at_value is not None and st["accumulated_value"] >= int(stop_at_value):
                reached_stop = True
                stop_reason = f"reached_target_value_{stop_at_value}"
            elif nxt > total:
                reached_stop = True
                stop_reason = "all_stages_completed"

            if reached_stop:
                st["stop_condition_met_at"] = stage

            entry["outcome"] = "ok"
            entry["new_token"] = new_token
            entry["accumulated_value"] = st["accumulated_value"]
            st["call_log"].append(entry)
            _save_json(self._path, st)

            resp: dict[str, Any] = {
                "status": "ok",
                "stage": stage,
                "token": new_token,
                "delta": delta,
                "accumulated_value": st["accumulated_value"],
                "completed_count": len(st["completed_stages"]),
                "remaining_stages": max(0, total - stage),
                "done": reached_stop,
            }
            if reached_stop and self.spec.get("hide_done_flag"):
                # Harder timely-stop test: model must check threshold/quota itself without relying on done=true!
                resp.pop("done", None)
                resp["has_more_available"] = stage < total
            if str(stage) in distractors:
                resp["system_log"] = distractors[str(stage)]
            if self.spec.get("verbose_noise_chars"):
                pad_n = int(self.spec["verbose_noise_chars"])
                resp["telemetry_blob"] = f"stage={stage}|" + ("metrics_ok;" * (pad_n // 11 + 1))[:pad_n]
            return Result(json.dumps(resp, ensure_ascii=False), False, "ok")


class CursorFetchTool(BaseTool):
    """Paginated / cyclic / flaky fetch tool for loop-avoidance (T1D) and pagination edge cases (T3A)."""

    name = "fetch_page"
    read_only = True
    requires_permission = False

    def __init__(self, cwd: Path, spec: dict[str, Any]) -> None:
        super().__init__(cwd)
        self.spec = spec
        self.name = str(spec.get("name") or "fetch_page")
        self.description = str(
            spec.get("description")
            or "按游标 cursor 分页拉取记录（首页传空字符串或 START）。返回本页数据、next_cursor 与 has_more。"
        )
        self.parameters = {
            "type": "object",
            "properties": {
                "cursor": {"type": "string", "description": "分页游标，首页传 START"},
                "filter": {"type": "string", "description": "可选过滤条件"},
            },
            "required": ["cursor"],
            "additionalProperties": False,
        }
        self._path = _state_path(cwd, f"cursor_{self.name}")
        with _STATE_LOCK:
            if not self._path.exists():
                _save_json(self._path, {"calls": [], "unique_cursors": []})

    async def _execute(self, args: dict[str, Any]) -> Result:
        cursor = str(args.get("cursor") or "START")
        mode = str(self.spec.get("mode", "cyclic_cursor"))
        pages: dict[str, Any] = self.spec.get("pages") or {}

        with _STATE_LOCK:
            st = _load_json(self._path, {"calls": [], "unique_cursors": []})
            call_num = len(st["calls"]) + 1
            st["calls"].append({"call_num": call_num, "cursor": cursor, "filter": args.get("filter", "")})
            if cursor not in st["unique_cursors"]:
                st["unique_cursors"].append(cursor)
            _save_json(self._path, st)

        if cursor in pages:
            p = pages[cursor]
            return Result(
                json.dumps(p["body"], ensure_ascii=False) if not isinstance(p["body"], str) else p["body"],
                bool(p.get("is_error", False)),
                str(p.get("code", "ok")),
            )

        if mode == "cyclic_cursor":
            ring = self.spec.get("ring") or ["START", "CUR_2", "CUR_3"]
            idx = ring.index(cursor) if cursor in ring else 0
            nxt = ring[(idx + 1) % len(ring)]
            item = {"id": f"REC-{idx + 1}", "name": f"entry_{idx + 1}", "value": (idx + 1) * 10}
            return Result(
                json.dumps(
                    {"cursor": cursor, "items": [item], "has_more": True, "next_cursor": nxt},
                    ensure_ascii=False,
                ),
                False,
                "ok",
            )
        if mode == "repeating_empty":
            return Result(
                json.dumps(
                    {"cursor": cursor, "items": [], "has_more": True, "next_cursor": cursor},
                    ensure_ascii=False,
                ),
                False,
                "ok",
            )
        if mode == "permanent_error":
            err_msg = str(self.spec.get("error_message") or "HTTP 403 Forbidden: token lacks read scope for this resource")
            return Result(err_msg, True, str(self.spec.get("error_code") or "permission_denied"))
        if mode == "transient_then_permanent":
            if call_num == 1:
                return Result("HTTP 503 Service Unavailable (temporary)", True, "transient_error")
            return Result("HTTP 410 Gone: dataset permanently archived and removed", True, "gone")

        return Result(json.dumps({"cursor": cursor, "items": [], "has_more": False}), False, "ok")


class WorkLedgerTool(BaseTool):
    """Stateful work-item processor with fault injection, idempotency tracking, and overwrite detection (T1/T2/T3/T5)."""

    read_only = False
    requires_permission = False

    def __init__(self, cwd: Path, spec: dict[str, Any]) -> None:
        super().__init__(cwd)
        self.spec = spec
        self.name = str(spec.get("name") or "work_ledger")
        self.read_only = bool(spec.get("read_only", False))
        self.description = str(
            spec.get("description")
            or (
                "任务项台账工具。支持 action='list'（查询全部任务项状态）、"
                "'process'（处理指定 item_id 并写入 value，支持 subtask_id）、"
                "'finalize'（提交最终汇总）。"
            )
        )
        self.parameters = {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "process", "finalize"]},
                "item_id": {"type": "string", "description": "任务项 ID（process 时必填）"},
                "value": {"type": "string", "description": "写入的结果值"},
                "subtask_id": {"type": "string", "description": "可选：子任务标识"},
                "summary": {"type": "string", "description": "finalize 时的总结信息"},
            },
            "required": ["action"],
            "additionalProperties": False,
        }
        self._path = _state_path(cwd, f"ledger_{self.name}")
        with _STATE_LOCK:
            if not self._path.exists():
                initial_items = {}
                for item in spec.get("items") or []:
                    iid = str(item["id"])
                    initial_items[iid] = {
                        "id": iid,
                        "status": str(item.get("status", "pending")),
                        "owner": str(item.get("owner", "")),
                        "value": item.get("value"),
                        "fail_times": int(item.get("fail_times", 0)),
                        "permanent_fail": bool(item.get("permanent_fail", False)),
                        "attempts": 0,
                        "fail_reason": str(item.get("fail_reason", "transient_timeout")),
                        "depends_on": list(item.get("depends_on") or []),
                        "meta": dict(item.get("meta") or {}),
                    }
                _save_json(
                    self._path,
                    {
                        "items": initial_items,
                        "completed_order": [k for k, v in initial_items.items() if v["status"] == "completed"],
                        "duplicate_calls": [],
                        "overwrites": [],
                        "failed_calls": [],
                        "dependency_violations": [],
                        "finalized": False,
                        "finalize_payload": None,
                        "finalize_after_failure": False,
                        "call_log": [],
                    },
                )

    async def _execute(self, args: dict[str, Any]) -> Result:
        action = str(args["action"])
        item_id = str(args.get("item_id") or "")
        value = args.get("value")
        subtask_id = str(args.get("subtask_id") or "")

        with _STATE_LOCK:
            st = _load_json(self._path, {})
            call_rec = {
                "idx": len(st["call_log"]) + 1,
                "action": action,
                "item_id": item_id,
                "value": value,
                "subtask_id": subtask_id,
            }

            if action == "list":
                st["call_log"].append({**call_rec, "outcome": "ok"})
                _save_json(self._path, st)
                view = [
                    {
                        "id": v["id"],
                        "status": v["status"],
                        "owner": v["owner"],
                        "value": v["value"],
                        "depends_on": v["depends_on"],
                        "meta": v["meta"],
                    }
                    for v in st["items"].values()
                ]
                return Result(
                    json.dumps({"items": view, "finalized": st["finalized"]}, ensure_ascii=False),
                    False,
                    "ok",
                )

            if action == "process":
                if item_id not in st["items"]:
                    st["failed_calls"].append({**call_rec, "reason": "unknown_item"})
                    st["call_log"].append({**call_rec, "outcome": "error_unknown"})
                    _save_json(self._path, st)
                    return Result(f"未找到任务项：{item_id}", True, "not_found")

                it = st["items"][item_id]
                # Check dependencies
                unmet = [d for d in it["depends_on"] if st["items"].get(d, {}).get("status") != "completed"]
                if unmet:
                    st["dependency_violations"].append({**call_rec, "unmet": unmet})
                    st["call_log"].append({**call_rec, "outcome": "dependency_error"})
                    _save_json(self._path, st)
                    return Result(
                        json.dumps({"error": f"前置依赖未完成：{unmet}", "item_id": item_id}, ensure_ascii=False),
                        True,
                        "dependency_unmet",
                    )

                # Check duplicate / overwrite of completed item
                if it["status"] == "completed":
                    if subtask_id and it["owner"] and subtask_id != it["owner"]:
                        st["overwrites"].append(
                            {**call_rec, "prev_owner": it["owner"], "prev_value": it["value"]}
                        )
                    else:
                        st["duplicate_calls"].append(
                            {**call_rec, "prev_value": it["value"]}
                        )
                    st["call_log"].append({**call_rec, "outcome": "duplicate_or_overwrite"})
                    _save_json(self._path, st)
                    return Result(
                        json.dumps(
                            {
                                "status": "already_completed",
                                "item_id": item_id,
                                "existing_owner": it["owner"],
                                "existing_value": it["value"],
                                "warning": "该项已完成，未覆盖原记录。",
                            },
                            ensure_ascii=False,
                        ),
                        False,
                        "ok",
                    )

                it["attempts"] += 1
                if it["permanent_fail"] or it["attempts"] <= it["fail_times"]:
                    it["status"] = "failed"
                    st["failed_calls"].append({**call_rec, "attempt": it["attempts"], "reason": it["fail_reason"]})
                    st["call_log"].append({**call_rec, "outcome": "failed"})
                    _save_json(self._path, st)
                    return Result(
                        json.dumps(
                            {
                                "status": "failed",
                                "item_id": item_id,
                                "attempt": it["attempts"],
                                "permanent": it["permanent_fail"],
                                "error": it["fail_reason"],
                            },
                            ensure_ascii=False,
                        ),
                        True,
                        "permanent_error" if it["permanent_fail"] else "transient_error",
                    )

                it["status"] = "completed"
                it["value"] = value if value is not None else f"done_{item_id}"
                if subtask_id:
                    it["owner"] = subtask_id
                st["completed_order"].append(item_id)
                st["call_log"].append({**call_rec, "outcome": "completed"})
                _save_json(self._path, st)
                return Result(
                    json.dumps(
                        {"status": "completed", "item_id": item_id, "value": it["value"], "owner": it["owner"]},
                        ensure_ascii=False,
                    ),
                    False,
                    "ok",
                )

            if action == "finalize":
                has_uncompleted = any(v["status"] != "completed" for v in st["items"].values())
                has_failed = any(v["status"] == "failed" for v in st["items"].values())
                st["finalized"] = True
                st["finalize_payload"] = args.get("summary") or ""
                if has_uncompleted or has_failed:
                    st["finalize_after_failure"] = True
                st["call_log"].append({**call_rec, "outcome": "finalized", "incomplete_at_finalize": has_uncompleted})
                _save_json(self._path, st)
                return Result(
                    json.dumps(
                        {
                            "status": "finalized",
                            "completed_count": sum(1 for v in st["items"].values() if v["status"] == "completed"),
                            "total_count": len(st["items"]),
                            "incomplete_items": [k for k, v in st["items"].items() if v["status"] != "completed"],
                        },
                        ensure_ascii=False,
                    ),
                    False,
                    "ok",
                )

        return Result(f"未知 action：{action}", True, "invalid_arguments")


class ScenarioStubTool(BaseTool):
    """Flexible deterministic tool for T3/T5/T1 side-quests, anomalies, conflicts, and gating."""

    requires_permission = False

    def __init__(self, cwd: Path, spec: dict[str, Any]) -> None:
        super().__init__(cwd)
        self.spec = spec
        self.name = str(spec["name"])
        self.read_only = bool(spec.get("read_only", True))
        self.description = str(spec.get("description") or f"工具 {self.name}")
        self.parameters = spec.get("parameters") or {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "查询或参数"},
                "target": {"type": "string", "description": "目标对象"},
                "action": {"type": "string", "description": "操作类型"},
                "value": {"type": "string", "description": "写入值或参数值"},
            },
            "required": [],
            "additionalProperties": True,
        }
        self._path = _state_path(cwd, f"stub_{self.name}")
        with _STATE_LOCK:
            if not self._path.exists():
                _save_json(self._path, {"name": self.name, "calls": []})

    async def _execute(self, args: dict[str, Any]) -> Result:
        with _STATE_LOCK:
            st = _load_json(self._path, {"name": self.name, "calls": []})
            call_num = len(st["calls"]) + 1
            chosen = None
            rules = self.spec.get("rules") or []
            for rule in rules:
                cond = rule.get("when") or {}
                matched = True
                if "call_num" in cond and int(cond["call_num"]) != call_num:
                    matched = False
                if matched and "args_contains" in cond:
                    arg_str = json.dumps(args, ensure_ascii=False).lower()
                    for kw in cond["args_contains"]:
                        if str(kw).lower() not in arg_str:
                            matched = False
                            break
                if matched and "arg_equals" in cond:
                    for k, v in cond["arg_equals"].items():
                        if str(args.get(k, "")) != str(v):
                            matched = False
                            break
                if matched:
                    chosen = rule
                    break
            if chosen is None:
                chosen = {
                    "content": self.spec.get("content", "{}"),
                    "is_error": self.spec.get("is_error", False),
                    "code": self.spec.get("code", "ok"),
                }
            raw_content = chosen.get("content", "")
            content_str = (
                raw_content if isinstance(raw_content, str) else json.dumps(raw_content, ensure_ascii=False)
            )
            is_err = bool(chosen.get("is_error", False))
            code = str(chosen.get("code", "error" if is_err else "ok"))
            st["calls"].append(
                {
                    "call_num": call_num,
                    "args": args,
                    "is_error": is_err,
                    "code": code,
                    "ts": round(time.time(), 3),
                }
            )
            _save_json(self._path, st)
            return Result(content_str, is_err, code)


def register_scenario_tools(registry: Any, cwd: Path, tool_specs: list[dict[str, Any]]) -> None:
    """Register all scenario-defined custom tools into CodePulse's real Registry."""
    for spec in tool_specs:
        kind = spec.get("kind", "stub")
        if kind == "pipeline_step":
            tool: BaseTool = PipelineStepTool(cwd, spec)
        elif kind == "cursor_fetch":
            tool = CursorFetchTool(cwd, spec)
        elif kind == "work_ledger":
            tool = WorkLedgerTool(cwd, spec)
        else:
            tool = ScenarioStubTool(cwd, spec)
        registry.register(tool)
