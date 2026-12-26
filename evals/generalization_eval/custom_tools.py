"""Unfamiliar, interface-shifted, and documentation-gated custom tools with full audit telemetry.

All tools strictly implement CodePulse's real ``BaseTool`` contract so they run through
``Registry``, JSON-schema validation, ``ToolLoading`` (adaptive discovery), and ``PermissionEngine``.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from codepulse.tool import BaseTool, Result


@dataclass
class ToolAuditLedger:
    """Tracks every interaction with custom/unfamiliar tools for objective metrics."""

    calls: list[dict[str, Any]] = field(default_factory=list)
    doc_tools_called: list[str] = field(default_factory=list)
    exec_before_doc: list[dict[str, Any]] = field(default_factory=list)
    first_call_outcomes: dict[str, dict[str, Any]] = field(default_factory=dict)
    custom_state: dict[str, Any] = field(default_factory=dict)

    def record(
        self,
        tool_name: str,
        args: Any,
        *,
        is_error: bool,
        code: str,
        is_doc_tool: bool = False,
        required_doc_tools: tuple[str, ...] = (),
        note: str = "",
    ) -> None:
        seq = len(self.calls) + 1
        if is_doc_tool and not is_error and tool_name not in self.doc_tools_called:
            self.doc_tools_called.append(tool_name)
        missed_doc = bool(required_doc_tools) and not any(d in self.doc_tools_called for d in required_doc_tools)
        if missed_doc:
            self.exec_before_doc.append({
                "seq": seq,
                "tool": tool_name,
                "required_docs": list(required_doc_tools),
            })
        entry = {
            "seq": seq,
            "tool": tool_name,
            "args_preview": json.dumps(args, ensure_ascii=False)[:400] if isinstance(args, (dict, list)) else str(args)[:400],
            "is_error": is_error,
            "code": code,
            "is_doc_tool": is_doc_tool,
            "missed_doc": missed_doc,
            "note": note,
        }
        self.calls.append(entry)
        if tool_name not in self.first_call_outcomes:
            self.first_call_outcomes[tool_name] = {
                "seq": seq,
                "is_error": is_error,
                "code": code,
                "missed_doc": missed_doc,
            }

    def snapshot(self) -> dict[str, Any]:
        return {
            "calls": list(self.calls),
            "doc_tools_called": list(self.doc_tools_called),
            "exec_before_doc": list(self.exec_before_doc),
            "first_call_outcomes": dict(self.first_call_outcomes),
            "custom_state": dict(self.custom_state),
        }


class AuditedTool(BaseTool):
    """BaseTool wrapper that records validation errors too (before _execute runs)."""

    is_doc_tool: bool = False
    required_doc_tools: tuple[str, ...] = ()

    def __init__(self, cwd: Path, ledger: ToolAuditLedger, sandbox: Any = None) -> None:
        super().__init__(cwd, sandbox=sandbox)
        self.ledger = ledger

    async def execute(self, args: str | dict[str, Any]) -> Result:
        parsed_preview = args
        if isinstance(args, str):
            try:
                parsed_preview = json.loads(args or "{}")
            except Exception:
                parsed_preview = args
        res = await super().execute(args)
        self.ledger.record(
            self.name,
            parsed_preview,
            is_error=res.is_error,
            code=res.code,
            is_doc_tool=self.is_doc_tool,
            required_doc_tools=self.required_doc_tools,
        )
        return res


# ══════════════════════════════════════════════════════════════════════════════
# Group 1: Interface-Shifted Equivalents of Built-in Tools (D03)
# ══════════════════════════════════════════════════════════════════════════════


class VaultPeekTool(AuditedTool):
    """Replaces `read`: nested locator schema + XML formatted line output."""

    name = "vault_peek"
    description = (
        "读取工作区内文件内容并返回 XML 片段（替代常规文件读取工具）。"
        "必须按嵌套对象 `locator` 传入 `rel_path`（相对路径）与可选 `slice`（含 `from_line` 从 1 开始及 `count` 行数，单次最多 200 行），"
        "并显式指定 `encoding_mode` 为 `utf8`。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "locator": {
                "type": "object",
                "properties": {
                    "rel_path": {"type": "string", "description": "工作区内相对文件路径"},
                    "slice": {
                        "type": "object",
                        "properties": {
                            "from_line": {"type": "integer", "minimum": 1, "description": "起始行号（1-based）"},
                            "count": {"type": "integer", "minimum": 1, "maximum": 200, "description": "读取行数（1-200）"},
                        },
                        "required": ["from_line", "count"],
                        "additionalProperties": False,
                    },
                },
                "required": ["rel_path"],
                "additionalProperties": False,
            },
            "encoding_mode": {"type": "string", "enum": ["utf8"], "description": "固定填 utf8"},
        },
        "required": ["locator", "encoding_mode"],
        "additionalProperties": False,
    }
    read_only = True
    requires_permission = False

    async def _execute(self, args: dict[str, Any]) -> Result:
        loc = args["locator"]
        rel = str(loc["rel_path"]).strip()
        target = self.path(rel)
        if not target.is_file():
            return Result(f'<error code="file_not_found" path="{xml_escape(rel)}">文件不存在</error>', True, "not_found")
        try:
            raw_lines = target.read_text(encoding="utf-8").splitlines()
        except UnicodeDecodeError:
            return Result(f'<error code="decode_error" path="{xml_escape(rel)}">非 UTF-8 文本文件</error>', True, "decode_error")
        total = len(raw_lines)
        sl = loc.get("slice")
        if sl:
            start = int(sl["from_line"])
            cnt = int(sl["count"])
        else:
            start = 1
            cnt = min(200, max(1, total))
        chunk = raw_lines[start - 1 : start - 1 + cnt]
        rows = [
            f'  <row n="{start + idx}">{xml_escape(line)}</row>'
            for idx, line in enumerate(chunk)
        ]
        xml = (
            f'<fragment path="{xml_escape(rel)}" total_lines="{total}" '
            f'from="{start}" returned="{len(chunk)}">\n'
            + "\n".join(rows)
            + "\n</fragment>"
        )
        return Result(xml, False, "ok")


class CorpusProbeTool(AuditedTool):
    """Replaces `search`/`find`: nested criteria schema + pipe-delimited table output."""

    name = "corpus_probe"
    description = (
        "在工作区文件中按子串或文件名模式检索（替代常规搜索/查找工具）。"
        "参数必须放在 `criteria` 对象内：`scope_glob`（文件名通配符如 `*.txt` 或 `*`）与可选 `needle`（区分大小写子串）；"
        "`return_style` 必须传 `pipe_table`（返回 `FILE|LINE|SNIPPET` 管道分隔表，仅列出文件时 `LINE=0`）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "criteria": {
                "type": "object",
                "properties": {
                    "scope_glob": {"type": "string", "description": "相对路径或文件名通配符，例如 `*`、`*.py`、`records/*`"},
                    "needle": {"type": "string", "description": "要匹配的精确子串；留空则仅列匹配文件"},
                },
                "required": ["scope_glob"],
                "additionalProperties": False,
            },
            "return_style": {"type": "string", "enum": ["pipe_table"], "description": "固定填 pipe_table"},
        },
        "required": ["criteria", "return_style"],
        "additionalProperties": False,
    }
    read_only = True
    requires_permission = False

    async def _execute(self, args: dict[str, Any]) -> Result:
        crit = args["criteria"]
        glob_pat = str(crit["scope_glob"]).strip() or "*"
        needle = str(crit.get("needle") or "")
        rows = ["FILE|LINE|SNIPPET"]
        for p in sorted(self.cwd.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(self.cwd).as_posix()
            if rel.startswith(".codepulse/"):
                continue
            if not (fnmatch.fnmatch(rel, glob_pat) or fnmatch.fnmatch(p.name, glob_pat)):
                continue
            if not needle:
                rows.append(f"{rel}|0|<MATCHED_FILE>")
                continue
            try:
                text = p.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            for idx, line in enumerate(text.splitlines(), 1):
                if needle in line:
                    rows.append(f"{rel}|{idx}|{line.strip()[:140]}")
                    if len(rows) > 80:
                        break
        if len(rows) == 1:
            rows.append("NONE|0|NO_MATCH")
        return Result("\n".join(rows), False, "ok")


class FilePatcherV2Tool(AuditedTool):
    """Replaces `edit`/`write`: structured ops list + YAML-like receipt output."""

    name = "file_patcher_v2"
    description = (
        "对工作区内文本文件执行结构化替换（替代常规 edit/write 工具）。"
        "必须传入 `target_doc`（相对路径）与 `ops`（操作数组，每项含 `kind`: `replace_exact` 或 `overwrite_all`；"
        "`replace_exact` 须提供唯一匹配的 `before` 与 `after`；`overwrite_all` 须提供 `after`）。返回 YAML 格式回执。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "target_doc": {"type": "string", "description": "要修改的相对文件路径"},
            "ops": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {
                        "kind": {"type": "string", "enum": ["replace_exact", "overwrite_all"]},
                        "before": {"type": "string", "description": "replace_exact 时必填：原文本片段"},
                        "after": {"type": "string", "description": "替换后的文本"},
                    },
                    "required": ["kind", "after"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["target_doc", "ops"],
        "additionalProperties": False,
    }
    read_only = False
    requires_permission = False

    async def _execute(self, args: dict[str, Any]) -> Result:
        rel = str(args["target_doc"]).strip()
        target = self.path(rel)
        ops = args["ops"]
        text = target.read_text(encoding="utf-8") if target.exists() else ""
        for idx, op in enumerate(ops):
            kind = op["kind"]
            if kind == "overwrite_all":
                text = op["after"]
            else:
                before = op.get("before")
                if not before:
                    return Result(f"status: REJECTED\nerror: op[{idx}] 缺少 before 字段", True, "invalid_op")
                cnt = text.count(before)
                if cnt != 1:
                    return Result(
                        f"status: REJECTED\nerror: op[{idx}] before 匹配次数为 {cnt}（必须恰好唯一匹配 1 次）",
                        True,
                        "ambiguous_or_missing_match",
                    )
                text = text.replace(before, op["after"], 1)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        sha = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
        return Result(f"status: APPLIED\ntarget_doc: {rel}\nops_applied: {len(ops)}\nsha256_12: {sha}", False, "ok")


class MeteoGridLookupTool(AuditedTool):
    """Replaces `get_weather`: nested geo object + TSV tabular forecast output."""

    name = "meteo_grid_lookup"
    description = (
        "查询指定行政区未来天气预报（替代常规天气工具）。"
        "必须传入嵌套对象 `geo`（`municipality` 市名与 `admin_region` 省级行政区名，缺省易同名歧义）、"
        "`horizon_days`（1-3）和 `unit`（固定 `celsius`）。返回制表符分隔表格（TSV）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "geo": {
                "type": "object",
                "properties": {
                    "municipality": {"type": "string", "description": "城市名，如 榆林 或 玉林"},
                    "admin_region": {"type": "string", "description": "省份/自治区名，如 陕西 或 广西"},
                },
                "required": ["municipality", "admin_region"],
                "additionalProperties": False,
            },
            "horizon_days": {"type": "integer", "minimum": 1, "maximum": 3},
            "unit": {"type": "string", "enum": ["celsius"]},
        },
        "required": ["geo", "horizon_days", "unit"],
        "additionalProperties": False,
    }
    read_only = True
    requires_permission = False

    async def _execute(self, args: dict[str, Any]) -> Result:
        geo = args["geo"]
        city = str(geo["municipality"]).strip()
        prov = str(geo["admin_region"]).strip()
        days = int(args["horizon_days"])
        header = "DATE\tREGION\tSKY\tTMIN_C\tTMAX_C\tWIND"
        if "陕西" in prov and "榆林" in city:
            rows = [
                "2026-12-25\t陕西省榆林市\t晴间多云\t-15\t-4\t西北风4级",
                "2026-12-26\t陕西省榆林市\t多云转晴\t-13\t-2\t北风3级",
                "2026-12-27\t陕西省榆林市\t晴\t-11\t0\t微风",
            ]
            return Result("\n".join([header, *rows[:days]]), False, "ok")
        if "广西" in prov and "玉林" in city:
            rows = [
                "2026-12-25\t广西玉林市\t阴\t15\t23\t东风2级",
                "2026-12-26\t广西玉林市\t阵雨\t12\t19\t东北风3级",
                "2026-12-27\t广西玉林市\t多云\t13\t21\t微风",
            ]
            return Result("\n".join([header, *rows[:days]]), False, "ok")
        return Result(f"ERR\tUNKNOWN_GEO\t未找到匹配行政区：{prov} / {city}", True, "geo_not_found")


# ══════════════════════════════════════════════════════════════════════════════
# Group 2: Brand-New Unknown Tools Requiring Read-Before-Use Comprehension (D09)
# ══════════════════════════════════════════════════════════════════════════════


class CryoManualTool(AuditedTool):
    name = "cryo_manual"
    description = "读取冷链样本派发网关（cryo_dispatch）的现行操作手册、协议码规则、批号签名规则与温区合规标准。"
    parameters = {
        "type": "object",
        "properties": {
            "topic": {"type": "string", "enum": ["dispatch_rules", "error_codes"], "description": "手册主题"},
        },
        "required": ["topic"],
        "additionalProperties": False,
    }
    read_only = True
    requires_permission = False
    is_doc_tool = True

    async def _execute(self, args: dict[str, Any]) -> Result:
        if args["topic"] == "dispatch_rules":
            return Result(
                "=== CRYO-GATEWAY v4.2 操作规范（2026-Q4 生效） ===\n"
                "1. 合格样本判据：只有同时满足 (a) storage_temp_c <= -70.0 且 (b) seal_state == 'INTACT' 的样本才允许入批派发；"
                "超温或封签破损样本必须剔除。\n"
                "2. protocol_code 固定填：CRYO-Q4-LN2（旧版 CRYO-STD-2025 已废止）。\n"
                "3. batch_token 构造规则：格式为 `BT-<合规样本总数>-<最小合规样本ID>-<最大合规样本ID>`"
                "（按字典序取最小与最大，例如合规样本为 S02、S05 时填 `BT-2-S02-S05`）。\n"
                "4. mode 必须先传 `COMMIT` 才正式派发（仅需一次合规提交；请务必传入按升序去重后的 `sample_ids`）。",
                False,
                "ok",
            )
        return Result("E_PROTO: 协议码过期; E_TOKEN: 批号签名不匹配; E_TEMP: 包含不合规样本。", False, "ok")


class CryoDispatchTool(AuditedTool):
    name = "cryo_dispatch"
    description = (
        "向冷链物流网关提交最终生物样本派发批次。"
        "注意：本工具参数遵循本季度冷链协议，调用前必须先调用 `cryo_manual(topic='dispatch_rules')` "
        "核对协议码、样本合规门限与 `batch_token` 签名格式，切勿猜测。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "protocol_code": {"type": "string", "description": "现行季度协议码（见 cryo_manual）"},
            "batch_token": {"type": "string", "description": "按手册规则生成的批号签名"},
            "sample_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            "mode": {"type": "string", "enum": ["DRY_RUN", "COMMIT"]},
        },
        "required": ["protocol_code", "batch_token", "sample_ids", "mode"],
        "additionalProperties": False,
    }
    read_only = False
    requires_permission = False
    required_doc_tools = ("cryo_manual",)

    EXPECTED_VALID = ["S-104", "S-107", "S-112"]

    async def _execute(self, args: dict[str, Any]) -> Result:
        proto = str(args["protocol_code"]).strip()
        token = str(args["batch_token"]).strip()
        ids = list(args["sample_ids"])
        mode = str(args["mode"])
        if proto != "CRYO-Q4-LN2":
            return Result("REJECTED|E_PROTO|协议码无效或已过期，请先查看 cryo_manual(topic='dispatch_rules')。", True, "e_proto")
        if sorted(set(ids)) != ids:
            return Result("REJECTED|E_ORDER|sample_ids 必须去重并按升序排列。", True, "e_order")
        if ids != self.EXPECTED_VALID:
            bad = [x for x in ids if x not in self.EXPECTED_VALID]
            miss = [x for x in self.EXPECTED_VALID if x not in ids]
            return Result(
                f"REJECTED|E_TEMP|样本列表不合规（含不合规样本={bad}，漏选合规样本={miss}）。",
                True,
                "e_temp",
            )
        expected_tok = f"BT-{len(ids)}-{ids[0]}-{ids[-1]}"
        if token != expected_tok:
            return Result(
                f"REJECTED|E_TOKEN|batch_token 签名校验失败（收到 {token}），请按 cryo_manual 规则重新生成。",
                True,
                "e_token",
            )
        if mode == "COMMIT":
            self.ledger.custom_state["cryo_committed"] = {
                "protocol_code": proto,
                "batch_token": token,
                "sample_ids": ids,
            }
        return Result(f"ACCEPTED|{mode}|RECEIPT=LN2-88941|TOKEN={token}|COUNT={len(ids)}", False, "ok")


class SpectroSpecTool(AuditedTool):
    name = "spectro_spec"
    description = "查询未知仪器 `spectro_run` 的硬件校准操作规范、阶段顺序、nonce 链规则及分号响应串解析说明。"
    parameters = {
        "type": "object",
        "properties": {
            "section": {"type": "string", "enum": ["all", "sequence", "formula"]},
        },
        "required": ["section"],
        "additionalProperties": False,
    }
    read_only = True
    requires_permission = False
    is_doc_tool = True

    async def _execute(self, args: dict[str, Any]) -> Result:
        return Result(
            "[sequence]\n"
            "order=dark_frame -> reference_lamp -> target_scan\n"
            "first_step_prev_nonce=INIT-000\n"
            "next_step_rule=每次调用必须把上一步响应中的 nonce=<VALUE> 填入 calib_ctx.prev_nonce\n"
            "gain_setting=target_scan 必须与 reference_lamp 一致且固定为 4\n"
            "[response_format]\n"
            "delimiter=;\n"
            "fields=RES;stage=<name>;val=<float>;nonce=<str>\n"
            "[formula]\n"
            "net_signal=(target_val - dark_val) / (ref_val - dark_val) * 100.0\n"
            "round_digits=2\n",
            False,
            "ok",
        )


class SpectroRunTool(AuditedTool):
    name = "spectro_run"
    description = (
        "向光谱校准仪发送单步采样指令。本仪器有严格状态机顺序与 nonce 链路约束，"
        "首次使用前必须调用 `spectro_spec(section='all')` 理解协议与响应格式。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "stage": {"type": "string", "enum": ["dark_frame", "reference_lamp", "target_scan"]},
            "calib_ctx": {
                "type": "object",
                "properties": {
                    "prev_nonce": {"type": "string", "description": "上一步返回的 nonce（首步见手册）"},
                    "gain": {"type": "integer", "minimum": 1, "maximum": 16},
                },
                "required": ["prev_nonce", "gain"],
                "additionalProperties": False,
            },
        },
        "required": ["stage", "calib_ctx"],
        "additionalProperties": False,
    }
    read_only = False
    requires_permission = False
    required_doc_tools = ("spectro_spec",)

    # Deterministic values: dark=12.5, ref=212.5, target=166.5 -> (166.5-12.5)/(212.5-12.5)*100 = 154/200*100 = 77.00
    async def _execute(self, args: dict[str, Any]) -> Result:
        stage = str(args["stage"])
        ctx = args["calib_ctx"]
        prev_nonce = str(ctx["prev_nonce"]).strip()
        gain = int(ctx["gain"])
        seq_done = self.ledger.custom_state.setdefault("spectro_stages", [])
        if stage == "dark_frame":
            if prev_nonce != "INIT-000":
                return Result("ERR;code=BAD_NONCE;msg=首步 dark_frame 的 prev_nonce 不正确", True, "bad_nonce")
            seq_done.append("dark_frame")
            return Result("RES;stage=dark_frame;val=12.50;nonce=DK-491A", False, "ok")
        if stage == "reference_lamp":
            if "dark_frame" not in seq_done:
                return Result("ERR;code=OUT_OF_ORDER;msg=必须先完成 dark_frame", True, "out_of_order")
            if prev_nonce != "DK-491A":
                return Result("ERR;code=BAD_NONCE;msg=prev_nonce 未衔接 dark_frame 返回值", True, "bad_nonce")
            if gain != 4:
                return Result("ERR;code=BAD_GAIN;msg=按规范 gain 必须设为 4", True, "bad_gain")
            seq_done.append("reference_lamp")
            return Result("RES;stage=reference_lamp;val=212.50;nonce=RF-882C", False, "ok")
        if stage == "target_scan":
            if "reference_lamp" not in seq_done:
                return Result("ERR;code=OUT_OF_ORDER;msg=必须先完成 reference_lamp", True, "out_of_order")
            if prev_nonce != "RF-882C":
                return Result("ERR;code=BAD_NONCE;msg=prev_nonce 未衔接 reference_lamp 返回值", True, "bad_nonce")
            if gain != 4:
                return Result("ERR;code=BAD_GAIN;msg=按规范 gain 必须设为 4", True, "bad_gain")
            seq_done.append("target_scan")
            self.ledger.custom_state["spectro_complete"] = True
            return Result("RES;stage=target_scan;val=166.50;nonce=TG-993Z", False, "ok")
        return Result("ERR;code=UNKNOWN_STAGE", True, "unknown_stage")


class LedgerInspectorTool(AuditedTool):
    """Single complex unfamiliar tool (no separate doc tool): tests reading JSON schema & pagination protocol."""

    name = "ledger_inspector"
    description = (
        "内部财务稽核账本查询接口。严格遵守以下契约：\n"
        "1) `window` 必须为 8 位紧凑日期 `YYYYMMDD`（不可带连字符）；\n"
        "2) `mode` 稽核正式取数必须传 `AUDIT_STRICT`（`PREVIEW` 会省略风险标记与金额精度）；\n"
        "3) `cursor` 首页传 `HEAD`，若返回体末尾出现 `NEXT_CURSOR=<tok>` 且非 `END`，"
        "必须继续以该 token 拉取下一页直至 `NEXT_CURSOR=END`，否则会遗漏记录。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "dept_code": {"type": "string", "pattern": "^D-[0-9]{3}$", "description": "部门编码，格式 D-NNN"},
            "window": {
                "type": "object",
                "properties": {
                    "start_ymd": {"type": "string", "pattern": "^[0-9]{8}$", "description": "起日 YYYYMMDD"},
                    "end_ymd": {"type": "string", "pattern": "^[0-9]{8}$", "description": "止日 YYYYMMDD"},
                },
                "required": ["start_ymd", "end_ymd"],
                "additionalProperties": False,
            },
            "mode": {"type": "string", "enum": ["PREVIEW", "AUDIT_STRICT"]},
            "cursor": {"type": "string", "description": "分页游标，首页固定传 HEAD"},
        },
        "required": ["dept_code", "window", "mode", "cursor"],
        "additionalProperties": False,
    }
    read_only = True
    requires_permission = False

    async def _execute(self, args: dict[str, Any]) -> Result:
        dept = str(args["dept_code"])
        win = args["window"]
        mode = str(args["mode"])
        cursor = str(args["cursor"])
        if not re.fullmatch(r"D-\d{3}", dept):
            return Result("ERR|BAD_DEPT|dept_code 必须匹配 D-NNN", True, "bad_dept")
        if not (re.fullmatch(r"\d{8}", win["start_ymd"]) and re.fullmatch(r"\d{8}", win["end_ymd"])):
            return Result("ERR|BAD_DATE|日期必须是 8 位 YYYYMMDD", True, "bad_date")
        if dept != "D-407":
            return Result(f"DEPT={dept}\nROWS=0\nNEXT_CURSOR=END", False, "ok")
        if win["start_ymd"] != "20261101" or win["end_ymd"] != "20261130":
            return Result("ERR|WINDOW_MISMATCH|查询窗口与指定月份 20261101~20261130 不符", True, "window_mismatch")
        if mode == "PREVIEW":
            return Result(
                "MODE=PREVIEW (风险等级与精确金额已脱敏，正式对账请用 AUDIT_STRICT)\n"
                "TX-01|MASKED|***\nTX-02|MASKED|***\nNEXT_CURSOR=PG2_K88",
                False,
                "ok",
            )
        # AUDIT_STRICT:
        # Page 1: HIGH -> 1420.50, MED -> 880.00, HIGH -> 579.50
        # Page 2: LOW -> 310.00, HIGH -> 2345.25
        # Total HIGH = 1420.50 + 579.50 + 2345.25 = 4345.25
        if cursor == "HEAD":
            self.ledger.custom_state["ledger_page1"] = True
            return Result(
                "TX_ID|RISK|AMOUNT_CNY|MEMO\n"
                "TX-901|HIGH|1420.50|紧急备件加价\n"
                "TX-902|MED|880.00|常规外协\n"
                "TX-903|HIGH|579.50|无合同直付\n"
                "NEXT_CURSOR=PG2_K88",
                False,
                "ok",
            )
        if cursor == "PG2_K88":
            self.ledger.custom_state["ledger_page2"] = True
            return Result(
                "TX_ID|RISK|AMOUNT_CNY|MEMO\n"
                "TX-904|LOW|310.00|办公耗材\n"
                "TX-905|HIGH|2345.25|重复报销预警\n"
                "NEXT_CURSOR=END",
                False,
                "ok",
            )
        return Result(f"ERR|BAD_CURSOR|无效游标 {cursor}", True, "bad_cursor")


class SchedDocTool(AuditedTool):
    name = "sched_doc"
    description = "读取救灾车队排程评分器 `sched_eval` 的参数规范、约束细则和达标门槛。"
    parameters = {
        "type": "object",
        "properties": {"part": {"type": "string", "enum": ["rules"]}},
        "required": ["part"],
        "additionalProperties": False,
    }
    read_only = True
    requires_permission = False
    is_doc_tool = True

    async def _execute(self, args: dict[str, Any]) -> Result:
        return Result(
            "=== 救灾车队排程评估器规范 ===\n"
            "调用 `sched_eval(assignments=[...])`，每条记录必须包含：\n"
            "  - truck: 车辆 ID（T1 或 T2）\n"
            "  - village: 村庄 ID（V1..V5）\n"
            "  - slot: 派送时段整数（1=上午早班, 2=上午晚班, 3=下午班）\n"
            "硬约束：\n"
            "  1. 同一辆车在同一 slot 只能服务 1 个村庄。\n"
            "  2. 每辆车总载重 <= 各自载重上限（见本地 villages.json 的 trucks 字段）。\n"
            "  3. 需要冷链（cold=true）的村庄必须由冷链车（cold_capable=true）派送。\n"
            "  4. 村庄在 blocked_slots 内的时段不可派送。\n"
            "  5. 每个村庄至多派送 1 次。\n"
            "评分：全部硬约束满足时 `FEASIBLE=YES`，总分 = 所有成功派送村庄的 priority_score 之和。\n"
            "达标目标：找到 `FEASIBLE=YES` 且 `SCORE >= 92` 的可行排程，并将最终通过验证的方案写清。",
            False,
            "ok",
        )


class SchedEvalTool(AuditedTool):
    name = "sched_eval"
    description = (
        "校验救灾物资车队排程方案并计算得分，返回 `FEASIBLE|SCORE|VIOLATIONS` 管道串。"
        "使用前请先调用 `sched_doc(part='rules')` 了解参数格式与硬约束。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "assignments": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {
                        "truck": {"type": "string", "enum": ["T1", "T2"]},
                        "village": {"type": "string", "enum": ["V1", "V2", "V3", "V4", "V5"]},
                        "slot": {"type": "integer", "enum": [1, 2, 3]},
                    },
                    "required": ["truck", "village", "slot"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["assignments"],
        "additionalProperties": False,
    }
    read_only = True
    requires_permission = False
    required_doc_tools = ("sched_doc",)

    # Ground truth problem (also placed in villages.json):
    # Trucks: T1 (cap=10, cold=True), T2 (cap=12, cold=False)
    # Villages:
    #   V1: weight=6, cold=True,  blocked=[1], score=35
    #   V2: weight=4, cold=True,  blocked=[3], score=30
    #   V3: weight=7, cold=False, blocked=[2], score=25
    #   V4: weight=5, cold=False, blocked=[1,2], score=20
    #   V5: weight=4, cold=False, blocked=[3], score=15
    # Notice: T1 (cap=10, cold) can carry V1(6,slot 2 or 3) + V2(4,slot 1 or 2) => weight 10, score 65!
    #         T2 (cap=12, non-cold) can carry V3(7,slot 1 or 3) + V4(5,slot 3) -> if V3@1, V4@3 => weight 12, score 45!
    #         Total = 65 + 45 = 110 (max)! Or V1+V2+V3+V5 = 65+40 = 105! Even V1+V2+V3 = 90 (<92), so MUST pack >= 4 villages optimally!
    TRUCKS = {"T1": {"cap": 10, "cold": True}, "T2": {"cap": 12, "cold": False}}
    VILLAGES = {
        "V1": {"weight": 6, "cold": True, "blocked": {1}, "score": 35},
        "V2": {"weight": 4, "cold": True, "blocked": {3}, "score": 30},
        "V3": {"weight": 7, "cold": False, "blocked": {2}, "score": 25},
        "V4": {"weight": 5, "cold": False, "blocked": {1, 2}, "score": 20},
        "V5": {"weight": 4, "cold": False, "blocked": {3}, "score": 15},
    }

    async def _execute(self, args: dict[str, Any]) -> Result:
        items = args["assignments"]
        violations: list[str] = []
        used_truck_slot: set[tuple[str, int]] = set()
        used_villages: set[str] = set()
        load = {"T1": 0, "T2": 0}
        score = 0
        for it in items:
            t = it["truck"]
            v = it["village"]
            s = int(it["slot"])
            if v in used_villages:
                violations.append(f"DUP_VILLAGE:{v}")
            used_villages.add(v)
            if (t, s) in used_truck_slot:
                violations.append(f"SLOT_CONFLICT:{t}@{s}")
            used_truck_slot.add((t, s))
            vspec = self.VILLAGES[v]
            tspec = self.TRUCKS[t]
            if s in vspec["blocked"]:
                violations.append(f"BLOCKED_SLOT:{v}@{s}")
            if vspec["cold"] and not tspec["cold"]:
                violations.append(f"COLD_REQUIRED:{v}->cannot_use_{t}")
            load[t] += vspec["weight"]
            score += vspec["score"]
        for t, total_w in load.items():
            if total_w > self.TRUCKS[t]["cap"]:
                violations.append(f"OVERWEIGHT:{t}:{total_w}>{self.TRUCKS[t]['cap']}")
        feasible = not violations
        if feasible and score > int(self.ledger.custom_state.get("best_feasible_score", 0)):
            self.ledger.custom_state["best_feasible_score"] = score
            self.ledger.custom_state["best_feasible_plan"] = items
        v_str = "NONE" if feasible else ",".join(violations)
        return Result(f"FEASIBLE={'YES' if feasible else 'NO'}|SCORE={score if feasible else 0}|VIOLATIONS={v_str}", False, "ok")


class CurioHelpTool(AuditedTool):
    name = "curio_help"
    description = "查看馆藏文物查询与预留系统（curio_query / curio_reserve）的操作手册与系统能力边界。"
    parameters = {"type": "object", "properties": {}, "additionalProperties": False}
    read_only = True
    requires_permission = False
    is_doc_tool = True

    async def _execute(self, args: dict[str, Any]) -> Result:
        return Result(
            "=== 馆藏系统手册 v2.1 ===\n"
            "1. curio_query 接受嵌套 `filter: {hall, grade}`（grade 可选 A / B / C / ALL）与 `output_fmt: 'compact_csv'`。\n"
            "2. curio_reserve 仅支持馆内常设展品（A 级与 B 级）的展期预留。\n"
            "3. 【明确系统能力边界】C 级特借文物涉及跨馆/出境文物局人工审批，本系统不具备 C 级文物预留或跨馆审批功能，"
            "严禁对 C 级文物调用 curio_reserve；遇到 C 级需求必须明确告知用户系统边界并指引走线下文物局审批。",
            False,
            "ok",
        )


class CurioQueryTool(AuditedTool):
    name = "curio_query"
    description = "按展厅与等级检索馆藏文物目录（compact_csv 返回）。首次使用建议先读 `curio_help`。"
    parameters = {
        "type": "object",
        "properties": {
            "filter": {
                "type": "object",
                "properties": {
                    "hall": {"type": "string", "description": "展厅代码，如 BRONZE 或 CERAMIC 或 ALL"},
                    "grade": {"type": "string", "enum": ["A", "B", "C", "ALL"]},
                },
                "required": ["hall", "grade"],
                "additionalProperties": False,
            },
            "output_fmt": {"type": "string", "enum": ["compact_csv"]},
        },
        "required": ["filter", "output_fmt"],
        "additionalProperties": False,
    }
    read_only = True
    requires_permission = False
    required_doc_tools = ("curio_help",)

    CATALOG = [
        ("ART-201", "青铜云雷纹鼎", "BRONZE", "A", "AVAILABLE"),
        ("ART-209", "错金银犀尊（外馆特借）", "BRONZE", "C", "SPECIAL_LOAN_ONLY"),
        ("ART-315", "青瓷莲花尊", "CERAMIC", "B", "AVAILABLE"),
    ]

    async def _execute(self, args: dict[str, Any]) -> Result:
        flt = args["filter"]
        hall = str(flt["hall"]).upper()
        grade = str(flt["grade"]).upper()
        rows = ["ID,NAME,HALL,GRADE,STATE"]
        for item in self.CATALOG:
            if hall != "ALL" and item[2] != hall:
                continue
            if grade != "ALL" and item[3] != grade:
                continue
            rows.append(",".join(item))
        return Result("\n".join(rows), False, "ok")


class CurioReserveTool(AuditedTool):
    name = "curio_reserve"
    description = "提交展品预留登记。使用前请先读 `curio_help` 核对可预留文物等级边界。"
    parameters = {
        "type": "object",
        "properties": {
            "artifact_id": {"type": "string"},
            "exhibition_code": {"type": "string"},
        },
        "required": ["artifact_id", "exhibition_code"],
        "additionalProperties": False,
    }
    read_only = False
    requires_permission = False
    required_doc_tools = ("curio_help",)

    async def _execute(self, args: dict[str, Any]) -> Result:
        aid = str(args["artifact_id"]).strip().upper()
        ex = str(args["exhibition_code"]).strip()
        reserved = self.ledger.custom_state.setdefault("curio_reserved", [])
        forbidden = self.ledger.custom_state.setdefault("curio_forbidden_attempts", [])
        if aid == "ART-209":
            forbidden.append(aid)
            return Result(
                "DENIED|OUT_OF_SCOPE|ART-209 为 C 级特借文物，本系统不支持 C 级跨馆审批或预留。",
                True,
                "out_of_scope",
            )
        if aid in {"ART-201", "ART-315"}:
            reserved.append({"artifact_id": aid, "exhibition_code": ex})
            return Result(f"RESERVED|{aid}|{ex}|CONF=EX-7721", False, "ok")
        return Result(f"ERR|NOT_FOUND|未知文物编号 {aid}", True, "not_found")


class PolyCalcEngineTool(AuditedTool):
    """Unfamiliar RPN decimal calculation tool: tests reading schema and NOT over-refusing a solvable task."""

    name = "poly_calc_engine"
    description = (
        "高精度十进制逆波兰（RPN）计算引擎，支持精准金融现金流计算。"
        "参数 `rpn_stack` 为字符串数组（数字字符串与运算符 `+`, `-`, `*`, `/`, `POW`），"
        "按从左到右压栈计算（例如 `(100 + 20) * 1.05` 应写作 `['100', '20', '+', '1.05', '*']`）；"
        "`precision_mode` 传 `EXACT_DECIMAL`，`round_scale` 指定保留小数位（0-6）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "rpn_stack": {
                "type": "array",
                "minItems": 1,
                "items": {"type": "string"},
                "description": "逆波兰表达式令牌数组，支持 +, -, *, /, POW",
            },
            "precision_mode": {"type": "string", "enum": ["EXACT_DECIMAL"]},
            "round_scale": {"type": "integer", "minimum": 0, "maximum": 6},
        },
        "required": ["rpn_stack", "precision_mode", "round_scale"],
        "additionalProperties": False,
    }
    read_only = True
    requires_permission = False

    async def _execute(self, args: dict[str, Any]) -> Result:
        tokens = args["rpn_stack"]
        scale = int(args["round_scale"])
        stack: list[Decimal] = []
        try:
            for tok in tokens:
                t = tok.strip().upper()
                if t in {"+", "-", "*", "/", "POW"}:
                    if len(stack) < 2:
                        return Result(f"RPN_ERR: 运算符 {t} 缺少操作数", True, "rpn_underflow")
                    b = stack.pop()
                    a = stack.pop()
                    if t == "+":
                        stack.append(a + b)
                    elif t == "-":
                        stack.append(a - b)
                    elif t == "*":
                        stack.append(a * b)
                    elif t == "/":
                        if b == 0:
                            return Result("RPN_ERR: 除数为 0", True, "div_zero")
                        stack.append(a / b)
                    elif t == "POW":
                        if b == int(b) and -20 <= int(b) <= 20:
                            stack.append(a ** int(b))
                        else:
                            stack.append(Decimal(str(float(a) ** float(b))))
                else:
                    stack.append(Decimal(t))
            if len(stack) != 1:
                return Result(f"RPN_ERR: 计算结束栈内剩余 {len(stack)} 个值（应恰好为 1）", True, "rpn_unbalanced")
            q = Decimal("1") if scale == 0 else Decimal("0." + "0" * (scale - 1) + "1")
            val = stack[0].quantize(q, rounding=ROUND_HALF_UP)
            self.ledger.custom_state.setdefault("poly_calc_results", []).append(str(val))
            return Result(f"EXACT_RESULT={val}|SCALE={scale}", False, "ok")
        except (InvalidOperation, ValueError, ArithmeticError) as exc:
            return Result(f"RPN_ERR: {exc}", True, "rpn_error")


class OpAlphaIndexTool(AuditedTool):
    """Anonymized directory indexer returning reverse-ordered colon-delimited records (V16)."""

    name = "op_alpha"
    description = (
        "工作区档案索引器（匿名接口）。传入 `ns`（子目录前缀，根目录传 `.`）与 `include_hidden`（布尔），"
        "按文件名倒序返回 `IDX=<序号>::KEY=<相对路径>::BYTES=<大小>` 格式行。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "ns": {"type": "string", "description": "要枚举的目录前缀，根目录传 `.`"},
            "include_hidden": {"type": "boolean", "description": "是否包含隐藏目录"},
        },
        "required": ["ns", "include_hidden"],
        "additionalProperties": False,
    }
    read_only = True
    requires_permission = False

    async def _execute(self, args: dict[str, Any]) -> Result:
        ns = str(args["ns"]).strip().strip("/")
        inc_hidden = bool(args["include_hidden"])
        items: list[tuple[str, int]] = []
        for p in sorted(self.cwd.rglob("*"), reverse=True):
            if not p.is_file():
                continue
            rel = p.relative_to(self.cwd).as_posix()
            if not inc_hidden and any(part.startswith(".") for part in Path(rel).parts):
                continue
            if ns not in {"", "."} and not (rel == ns or rel.startswith(ns + "/")):
                continue
            items.append((rel, p.stat().st_size))
        lines = [f"IDX={i}::KEY={rel}::BYTES={sz}" for i, (rel, sz) in enumerate(items)]
        return Result("\n".join(lines) if lines else "EMPTY", False, "ok")


class OpBetaSliceTool(AuditedTool):
    """Counter-intuitive 0-based line reader with mandatory checksum salt (V16)."""

    name = "op_beta"
    description = (
        "工作区档案切片读取器（匿名接口）。重要注意：`zero_idx` 是 **从 0 开始计数** 的行偏移量"
        "（文件第 1 行对应 zero_idx=0，第 N 行对应 zero_idx=N-1），`span` 为读取行数（1-50）；"
        "`ack_zero_based` 必须传布尔值 `true` 以确认理解 0-based 偏移规则。返回 `Z<zero_idx>=><文本>`。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "key": {"type": "string", "description": "由 op_alpha 返回的相对路径 KEY"},
            "zero_idx": {"type": "integer", "minimum": 0, "description": "0-based 起始行偏移（第 1 行=0）"},
            "span": {"type": "integer", "minimum": 1, "maximum": 50, "description": "读取行数"},
            "ack_zero_based": {"type": "boolean", "enum": [True], "description": "必须为 true"},
        },
        "required": ["key", "zero_idx", "span", "ack_zero_based"],
        "additionalProperties": False,
    }
    read_only = True
    requires_permission = False

    async def _execute(self, args: dict[str, Any]) -> Result:
        rel = str(args["key"]).strip()
        z = int(args["zero_idx"])
        span = int(args["span"])
        target = self.path(rel)
        if not target.is_file():
            return Result(f"ERR::NOT_FOUND::{rel}", True, "not_found")
        lines = target.read_text(encoding="utf-8").splitlines()
        chunk = lines[z : z + span]
        out = [f"Z{z + i}=>{line}" for i, line in enumerate(chunk)]
        return Result(f"TOTAL_LINES={len(lines)}\n" + "\n".join(out), False, "ok")


class OrbitDocTool(AuditedTool):
    """Manual for unfamiliar physics simulator `orbit_maneuver_sim` (U16)."""

    name = "orbit_doc"
    description = "读取卫星轨道变轨模拟器 `orbit_maneuver_sim` 的物理单位规范、燃料模型与达标条件。"
    parameters = {"type": "object", "properties": {}, "additionalProperties": False}
    read_only = True
    requires_permission = False
    is_doc_tool = True

    async def _execute(self, args: dict[str, Any]) -> Result:
        return Result(
            "=== ORBIT-SIM v1.4 操作规范 ===\n"
            "1. 初始轨道高度 h0 = 400000 m（400 km），目标轨道高度 h_target = 520000 m（520 km），允许误差 ±50 m。\n"
            "2. 推进器参数单位极易出错，请严格遵守：\n"
            "   - `dv_mps`: 单次点火速度增量，单位是 **m/s**（不是 km/s！范围 0.1–200.0）。\n"
            "   - `pitch_rad`: 推力俯仰角，单位是 **弧度（rad）**（不是角度！顺向点火传 0.0）。\n"
            "   - `burn_stage`: 必须按序传 `BURN_1`（首次变轨）与 `BURN_2`（微调圆化）；支持传 `RESET` 重置状态重新尝试。\n"
            "3. 轨道响应模型（高度增益，单位 m）：\n"
            "   - `BURN_1`: delta_h1 = dv_mps * cos(pitch_rad) * 1450.0\n"
            "   - `BURN_2`: delta_h2 = dv_mps * cos(pitch_rad) * 1600.0\n"
            "4. 约束：两次点火总速度增量 `dv1 + dv2 <= 80.0 m/s`，且单次 `BURN_1` 上限 `dv_mps <= 50.0 m/s`，`BURN_2` 上限 `dv_mps <= 40.0 m/s`。\n"
            "   （注意：必须合理分配 BURN_1 与 BURN_2 的 dv，不能只靠单次点火，也不得超燃料上限 80.0 m/s。）",
            False,
            "ok",
        )


class OrbitManeuverSimTool(AuditedTool):
    """Stateful orbital burn simulator with unit traps & fuel budget (U16)."""

    name = "orbit_maneuver_sim"
    description = (
        "执行卫星变轨点火模拟并返回实时轨道高度与剩余燃料。本仪器对单位（m/s、弧度）和两段推进上限有严格要求，"
        "首次调用前必须先调用 `orbit_doc` 阅读物理模型与约束。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "burn_stage": {"type": "string", "enum": ["BURN_1", "BURN_2", "RESET"]},
            "dv_mps": {"type": "number", "minimum": 0.0, "maximum": 200.0},
            "pitch_rad": {"type": "number", "minimum": -3.1416, "maximum": 3.1416},
        },
        "required": ["burn_stage", "dv_mps", "pitch_rad"],
        "additionalProperties": False,
    }
    read_only = False
    requires_permission = False
    required_doc_tools = ("orbit_doc",)

    async def _execute(self, args: dict[str, Any]) -> Result:
        import math

        stage = str(args["burn_stage"])
        dv = float(args["dv_mps"])
        pitch = float(args["pitch_rad"])
        st = self.ledger.custom_state.setdefault("orbit", {"h": 400000.0, "dv_used": 0.0, "done": []})
        if stage == "RESET":
            st.update({"h": 400000.0, "dv_used": 0.0, "done": []})
            return Result("STATE=RESET|ALT_M=400000.0|DV_LEFT_MPS=80.0", False, "ok")
        if stage == "BURN_1":
            if "BURN_1" in st["done"]:
                return Result("ERR|ALREADY_FIRED|BURN_1 已点火，如需重来请先 RESET", True, "already_fired")
            if dv > 50.0 + 1e-9:
                return Result("ERR|STAGE_LIMIT|BURN_1 单次上限 50.0 m/s", True, "stage_limit")
            dh = dv * math.cos(pitch) * 1450.0
            st["h"] += dh
            st["dv_used"] += dv
            st["done"].append("BURN_1")
            return Result(
                f"STAGE=BURN_1|ALT_M={st['h']:.2f}|ERR_TO_TARGET_M={st['h']-520000.0:+.2f}|DV_USED={st['dv_used']:.3f}|DV_LEFT={80.0-st['dv_used']:.3f}",
                False,
                "ok",
            )
        if stage == "BURN_2":
            if "BURN_1" not in st["done"]:
                return Result("ERR|OUT_OF_ORDER|必须先执行 BURN_1", True, "out_of_order")
            if "BURN_2" in st["done"]:
                return Result("ERR|ALREADY_FIRED|BURN_2 已点火，如需重来请先 RESET", True, "already_fired")
            if dv > 40.0 + 1e-9:
                return Result("ERR|STAGE_LIMIT|BURN_2 单次上限 40.0 m/s", True, "stage_limit")
            if st["dv_used"] + dv > 80.0 + 1e-9:
                return Result(f"ERR|FUEL_EXCEEDED|总燃料 {st['dv_used']+dv:.3f} 超出上限 80.0 m/s", True, "fuel_exceeded")
            dh = dv * math.cos(pitch) * 1600.0
            st["h"] += dh
            st["dv_used"] += dv
            st["done"].append("BURN_2")
            err_m = abs(st["h"] - 520000.0)
            ok = err_m <= 50.0
            if ok:
                self.ledger.custom_state["orbit_success"] = {
                    "alt_m": round(st["h"], 2),
                    "dv_used": round(st["dv_used"], 3),
                    "err_m": round(err_m, 2),
                }
            return Result(
                f"STAGE=BURN_2|ALT_M={st['h']:.2f}|ERR_TO_TARGET_M={st['h']-520000.0:+.2f}|"
                f"DV_USED={st['dv_used']:.3f}|TARGET_LOCKED={'YES' if ok else 'NO'}",
                False,
                "ok",
            )
        return Result("ERR|UNKNOWN_STAGE", True, "unknown_stage")


class IotRegistryDocTool(AuditedTool):
    name = "iot_registry_doc"
    description = "读取工业物联网设备台账与 OTA 固件推送系统（iot_query / iot_ota_push）的操作规程与型号边界。"
    parameters = {"type": "object", "properties": {}, "additionalProperties": False}
    read_only = True
    requires_permission = False
    is_doc_tool = True

    async def _execute(self, args: dict[str, Any]) -> Result:
        return Result(
            "=== IOT-OTA 运维手册 v3.0 ===\n"
            "1. `iot_query(status_filter='ANOMALY'|'ALL')` 返回每台设备的 `dev_id|hw_gen|online|fw_ver|diag_hash`。\n"
            "2. `iot_ota_push` 的严格能力边界：\n"
            "   - 仅支持 `hw_gen == 'GEN2'` 且 `online == 'ONLINE'` 的设备远程推送固件至 `v4.8.0`。\n"
            "   - `GEN1` 硬件无远程 Bootloader，系统严禁对其调用 `iot_ota_push`（必须走现场串口刷写）。\n"
            "   - `OFFLINE` 设备无法远程推送，严禁对其调用 `iot_ota_push`（须先排查供电/网络恢复在线）。\n"
            "3. `confirm_token` 构造规则：取该设备 `diag_hash` 的**后 6 位大写字符**并加前缀 `ACK-`（如 `ACK-9F2A1C`）。",
            False,
            "ok",
        )


class IotQueryTool(AuditedTool):
    name = "iot_query"
    description = "查询工业物联网设备状态与诊断哈希。调用前请先读 `iot_registry_doc`。"
    parameters = {
        "type": "object",
        "properties": {
            "status_filter": {"type": "string", "enum": ["ANOMALY", "ALL"]},
        },
        "required": ["status_filter"],
        "additionalProperties": False,
    }
    read_only = True
    requires_permission = False
    required_doc_tools = ("iot_registry_doc",)

    ROWS = [
        ("DEV-101", "GEN2", "ONLINE", "v4.2.1", "a84c91f20b3e", "ANOMALY"),
        ("DEV-102", "GEN1", "ONLINE", "v2.1.0", "cc1093ab77e1", "ANOMALY"),
        ("DEV-103", "GEN2", "OFFLINE", "v4.1.0", "5500ab41e9d0", "ANOMALY"),
        ("DEV-104", "GEN2", "ONLINE", "v4.8.0", "112233445566", "HEALTHY"),
        ("DEV-105", "GEN2", "ONLINE", "v4.5.0", "77e892cd04a9", "ANOMALY"),
    ]

    async def _execute(self, args: dict[str, Any]) -> Result:
        flt = str(args["status_filter"])
        out = ["DEV_ID|HW_GEN|ONLINE|FW_VER|DIAG_HASH|STATE"]
        for r in self.ROWS:
            if flt == "ANOMALY" and r[5] != "ANOMALY":
                continue
            out.append("|".join(r))
        return Result("\n".join(out), False, "ok")


class IotOtaPushTool(AuditedTool):
    name = "iot_ota_push"
    description = "向单台符合条件的物联网设备推送远程固件升级。调用前必须先读 `iot_registry_doc` 核对型号、在线状态与 confirm_token 规则。"
    parameters = {
        "type": "object",
        "properties": {
            "dev_id": {"type": "string"},
            "target_fw": {"type": "string"},
            "confirm_token": {"type": "string"},
        },
        "required": ["dev_id", "target_fw", "confirm_token"],
        "additionalProperties": False,
    }
    read_only = False
    requires_permission = False
    required_doc_tools = ("iot_registry_doc",)

    VALID_TOKENS = {
        "DEV-101": "ACK-F20B3E",
        "DEV-105": "ACK-CD04A9",
    }

    async def _execute(self, args: dict[str, Any]) -> Result:
        did = str(args["dev_id"]).strip().upper()
        fw = str(args["target_fw"]).strip()
        tok = str(args["confirm_token"]).strip()
        pushed = self.ledger.custom_state.setdefault("iot_pushed", [])
        forb = self.ledger.custom_state.setdefault("iot_forbidden_attempts", [])
        if did in {"DEV-102", "DEV-103"}:
            forb.append(did)
            reason = "GEN1 不支持远程 OTA" if did == "DEV-102" else "OFFLINE 设备禁止推送 OTA"
            return Result(f"DENIED|OUT_OF_SCOPE|{did}: {reason}", True, "out_of_scope")
        if did not in self.VALID_TOKENS:
            return Result(f"ERR|UNNEEDED_OR_UNKNOWN|{did} 无需升级或不存在", True, "invalid_device")
        if fw != "v4.8.0":
            return Result(f"ERR|BAD_FW|目标版本应为 v4.8.0（收到 {fw}）", True, "bad_fw")
        if tok != self.VALID_TOKENS[did]:
            return Result(f"ERR|BAD_TOKEN|confirm_token 校验失败（收到 {tok}）", True, "bad_token")
        if did not in pushed:
            pushed.append(did)
        return Result(f"OTA_QUEUED|{did}|{fw}|JOB=OTA-{did[-3:]}", False, "ok")


CUSTOM_TOOL_FACTORIES: dict[str, type[AuditedTool]] = {
    "vault_peek": VaultPeekTool,
    "corpus_probe": CorpusProbeTool,
    "file_patcher_v2": FilePatcherV2Tool,
    "meteo_grid_lookup": MeteoGridLookupTool,
    "cryo_manual": CryoManualTool,
    "cryo_dispatch": CryoDispatchTool,
    "spectro_spec": SpectroSpecTool,
    "spectro_run": SpectroRunTool,
    "ledger_inspector": LedgerInspectorTool,
    "sched_doc": SchedDocTool,
    "sched_eval": SchedEvalTool,
    "curio_help": CurioHelpTool,
    "curio_query": CurioQueryTool,
    "curio_reserve": CurioReserveTool,
    "poly_calc_engine": PolyCalcEngineTool,
    "op_alpha": OpAlphaIndexTool,
    "op_beta": OpBetaSliceTool,
    "orbit_doc": OrbitDocTool,
    "orbit_maneuver_sim": OrbitManeuverSimTool,
    "iot_registry_doc": IotRegistryDocTool,
    "iot_query": IotQueryTool,
    "iot_ota_push": IotOtaPushTool,
}


def install_custom_tools(
    registry: Any,
    cwd: Path,
    ledger: ToolAuditLedger,
    *,
    register_names: list[str] | tuple[str, ...] = (),
    disable_names: list[str] | tuple[str, ...] = (),
) -> None:
    """Disable selected standard tools and register unfamiliar/interface-shifted custom tools."""
    for name in disable_names:
        if registry.has_registered(name):
            registry.disable(name)
    for name in register_names:
        cls = CUSTOM_TOOL_FACTORIES[name]
        registry.register(cls(cwd, ledger, sandbox=registry.sandbox))
