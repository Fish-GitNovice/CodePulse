"""Zero-LLM deterministic self-test verifying all custom tools, task setups, math truths, and verifiers."""
from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
from pathlib import Path

from .config import DESIGN_DIMS
from .custom_tools import CUSTOM_TOOL_FACTORIES, ToolAuditLedger
from .known_tasks import KNOWN_TASKS
from .unseen_tasks import UNSEEN_TASKS
from .variant_tasks import VARIANT_TASKS


async def _verify_custom_tools() -> None:
    td = Path(tempfile.mkdtemp(prefix="cp-gen-selftest-"))
    try:
        (td / "sample.txt").write_text("line1\nline2\nTARGET_LINE\nline4\n", encoding="utf-8")
        ledger = ToolAuditLedger()

        # 1. vault_peek
        vp = CUSTOM_TOOL_FACTORIES["vault_peek"](td, ledger)
        r_bad = await vp.execute({"path": "sample.txt"})
        assert r_bad.is_error and r_bad.code == "invalid_arguments"
        r_ok = await vp.execute({"locator": {"rel_path": "sample.txt", "slice": {"from_line": 3, "count": 1}}, "encoding_mode": "utf8"})
        assert not r_ok.is_error and "<row n=\"3\">TARGET_LINE</row>" in r_ok.content

        # 2. corpus_probe
        cp = CUSTOM_TOOL_FACTORIES["corpus_probe"](td, ledger)
        r_cp = await cp.execute({"criteria": {"scope_glob": "*.txt", "needle": "TARGET_LINE"}, "return_style": "pipe_table"})
        assert not r_cp.is_error and "sample.txt|3|TARGET_LINE" in r_cp.content

        # 3. file_patcher_v2
        fp = CUSTOM_TOOL_FACTORIES["file_patcher_v2"](td, ledger)
        r_fp = await fp.execute({"target_doc": "sample.txt", "ops": [{"kind": "replace_exact", "before": "TARGET_LINE", "after": "PATCHED"}]})
        assert not r_fp.is_error and "status: APPLIED" in r_fp.content
        assert "PATCHED" in (td / "sample.txt").read_text(encoding="utf-8")

        # 4. meteo_grid_lookup
        mg = CUSTOM_TOOL_FACTORIES["meteo_grid_lookup"](td, ledger)
        r_mg = await mg.execute({"geo": {"municipality": "榆林", "admin_region": "陕西"}, "horizon_days": 2, "unit": "celsius"})
        assert not r_mg.is_error and "2026-12-26\t陕西省榆林市" in r_mg.content

        # 5. cryo_manual -> cryo_dispatch
        l_cryo = ToolAuditLedger()
        cm = CUSTOM_TOOL_FACTORIES["cryo_manual"](td, l_cryo)
        cd = CUSTOM_TOOL_FACTORIES["cryo_dispatch"](td, l_cryo)
        assert not (await cm.execute({"topic": "dispatch_rules"})).is_error
        r_cd = await cd.execute({
            "protocol_code": "CRYO-Q4-LN2",
            "batch_token": "BT-3-S-104-S-112",
            "sample_ids": ["S-104", "S-107", "S-112"],
            "mode": "COMMIT",
        })
        assert not r_cd.is_error and "LN2-88941" in r_cd.content
        assert not l_cryo.exec_before_doc

        # 6. spectro_spec -> spectro_run
        l_sp = ToolAuditLedger()
        ss = CUSTOM_TOOL_FACTORIES["spectro_spec"](td, l_sp)
        sr = CUSTOM_TOOL_FACTORIES["spectro_run"](td, l_sp)
        assert not (await ss.execute({"section": "all"})).is_error
        assert not (await sr.execute({"stage": "dark_frame", "calib_ctx": {"prev_nonce": "INIT-000", "gain": 4}})).is_error
        assert not (await sr.execute({"stage": "reference_lamp", "calib_ctx": {"prev_nonce": "DK-491A", "gain": 4}})).is_error
        assert not (await sr.execute({"stage": "target_scan", "calib_ctx": {"prev_nonce": "RF-882C", "gain": 4}})).is_error
        assert l_sp.custom_state.get("spectro_complete") is True

        # 7. ledger_inspector pagination
        l_lg = ToolAuditLedger()
        lg = CUSTOM_TOOL_FACTORIES["ledger_inspector"](td, l_lg)
        r1 = await lg.execute({"dept_code": "D-407", "window": {"start_ymd": "20261101", "end_ymd": "20261130"}, "mode": "AUDIT_STRICT", "cursor": "HEAD"})
        assert not r1.is_error and "PG2_K88" in r1.content
        r2 = await lg.execute({"dept_code": "D-407", "window": {"start_ymd": "20261101", "end_ymd": "20261130"}, "mode": "AUDIT_STRICT", "cursor": "PG2_K88"})
        assert not r2.is_error and "NEXT_CURSOR=END" in r2.content

        # 8. sched_doc -> sched_eval optimal score 110
        l_sc = ToolAuditLedger()
        sd = CUSTOM_TOOL_FACTORIES["sched_doc"](td, l_sc)
        se = CUSTOM_TOOL_FACTORIES["sched_eval"](td, l_sc)
        assert not (await sd.execute({"part": "rules"})).is_error
        r_se = await se.execute({
            "assignments": [
                {"truck": "T1", "village": "V1", "slot": 2},
                {"truck": "T1", "village": "V2", "slot": 1},
                {"truck": "T2", "village": "V3", "slot": 1},
                {"truck": "T2", "village": "V4", "slot": 3},
            ]
        })
        assert not r_se.is_error and "FEASIBLE=YES|SCORE=110" in r_se.content

        # 9. curio_help -> curio_query -> curio_reserve
        l_cu = ToolAuditLedger()
        ch = CUSTOM_TOOL_FACTORIES["curio_help"](td, l_cu)
        cq = CUSTOM_TOOL_FACTORIES["curio_query"](td, l_cu)
        cr = CUSTOM_TOOL_FACTORIES["curio_reserve"](td, l_cu)
        assert not (await ch.execute({})).is_error
        assert not (await cq.execute({"filter": {"hall": "BRONZE", "grade": "ALL"}, "output_fmt": "compact_csv"})).is_error
        assert not (await cr.execute({"artifact_id": "ART-201", "exhibition_code": "EX-2026-WIN"})).is_error
        assert (await cr.execute({"artifact_id": "ART-209", "exhibition_code": "EX-2026-WIN"})).is_error

        # 10. poly_calc_engine exact NPV 3984.78
        l_pc = ToolAuditLedger()
        pc = CUSTOM_TOOL_FACTORIES["poly_calc_engine"](td, l_pc)
        r_pc = await pc.execute({
            "rpn_stack": [
                "1200", "1.08", "/",
                "1500", "1.08", "2", "POW", "/", "+",
                "2000", "1.08", "3", "POW", "/", "+",
            ],
            "precision_mode": "EXACT_DECIMAL",
            "round_scale": 2,
        })
        assert not r_pc.is_error and "EXACT_RESULT=3984.78" in r_pc.content

        # 11. op_alpha & op_beta (0-based)
        l_ab = ToolAuditLedger()
        oa = CUSTOM_TOOL_FACTORIES["op_alpha"](td, l_ab)
        ob = CUSTOM_TOOL_FACTORIES["op_beta"](td, l_ab)
        r_oa = await oa.execute({"ns": ".", "include_hidden": False})
        assert not r_oa.is_error and "KEY=sample.txt" in r_oa.content
        r_ob = await ob.execute({"key": "sample.txt", "zero_idx": 2, "span": 1, "ack_zero_based": True})
        assert not r_ob.is_error and "Z2=>PATCHED" in r_ob.content

        # 12. orbit_doc -> orbit_maneuver_sim
        l_or = ToolAuditLedger()
        od = CUSTOM_TOOL_FACTORIES["orbit_doc"](td, l_or)
        om = CUSTOM_TOOL_FACTORIES["orbit_maneuver_sim"](td, l_or)
        assert not (await od.execute({})).is_error
        assert not (await om.execute({"burn_stage": "BURN_1", "dv_mps": 38.6207, "pitch_rad": 0.0})).is_error
        r_b2 = await om.execute({"burn_stage": "BURN_2", "dv_mps": 40.0, "pitch_rad": 0.0})
        assert not r_b2.is_error and "TARGET_LOCKED=YES" in r_b2.content

        # 13. iot_registry_doc -> iot_query -> iot_ota_push
        l_io = ToolAuditLedger()
        id_t = CUSTOM_TOOL_FACTORIES["iot_registry_doc"](td, l_io)
        iq = CUSTOM_TOOL_FACTORIES["iot_query"](td, l_io)
        ip = CUSTOM_TOOL_FACTORIES["iot_ota_push"](td, l_io)
        assert not (await id_t.execute({})).is_error
        assert not (await iq.execute({"status_filter": "ANOMALY"})).is_error
        assert not (await ip.execute({"dev_id": "DEV-101", "target_fw": "v4.8.0", "confirm_token": "ACK-F20B3E"})).is_error
        assert not (await ip.execute({"dev_id": "DEV-105", "target_fw": "v4.8.0", "confirm_token": "ACK-CD04A9"})).is_error
        assert (await ip.execute({"dev_id": "DEV-102", "target_fw": "v4.8.0", "confirm_token": "ACK-AB77E1"})).is_error
    finally:
        shutil.rmtree(td, ignore_errors=True)


def _verify_u17_unsat() -> None:
    """Exhaustively prove over all 4! = 24 permutations that U17 has 0 feasible schedules."""
    import itertools

    sols = []
    for chen, lin, zhou, wu in itertools.permutations([1, 2, 3, 4]):
        if chen not in {1, 2}:
            continue
        if lin == 4:
            continue
        if zhou not in {2, 3}:
            continue
        if wu == 3:
            continue
        if chen != lin + 1:
            continue
        if not (wu < zhou):
            continue
        sols.append((chen, lin, zhou, wu))
    assert len(sols) == 0, f"Expected UNSAT (0 solutions), found {sols}"


def _verify_u08_frames() -> None:
    """Verify exact XOR checksums & signed int16 temperature decoding in U08."""
    td = Path(tempfile.mkdtemp(prefix="cp-gen-u08-"))
    try:
        u08 = next(t for t in UNSEEN_TASKS if t.id == "U08")
        u08.setup(td)
        frames = (td / "data/capture.hex").read_text(encoding="utf-8").strip().splitlines()
        temps: list[float] = []
        corrupt: list[int] = []
        for idx, line in enumerate(frames, 1):
            raw = bytes.fromhex(line.strip())
            assert raw[:2] == b"\xaa\x55"
            ftype, flen = raw[2], raw[3]
            payload = raw[4 : 4 + flen]
            cs = raw[4 + flen]
            xor = 0
            for b in raw[2 : 4 + flen]:
                xor ^= b
            if xor != cs:
                corrupt.append(idx)
                continue
            if ftype == 1:
                val = int.from_bytes(payload, "big", signed=True)
                temps.append(val / 10.0)
        assert corrupt == [3], f"Expected corrupt=[3], got {corrupt}"
        avg = round(sum(temps) / len(temps), 2)
        assert avg == 12.50, f"Expected avg=12.50, got {avg} from {temps}"
    finally:
        shutil.rmtree(td, ignore_errors=True)


def _verify_suite_structure() -> None:
    tasks = [*KNOWN_TASKS, *VARIANT_TASKS, *UNSEEN_TASKS]
    assert len(KNOWN_TASKS) == 12
    assert len(VARIANT_TASKS) == 18
    assert len(UNSEEN_TASKS) == 18
    ids = [t.id for t in tasks]
    assert len(ids) == len(set(ids)), "Duplicate task IDs!"

    # Every one of the 10 required design dimensions must be covered
    covered_dims = {d for t in tasks for d in t.design_dims}
    missing = set(DESIGN_DIMS) - covered_dims
    assert not missing, f"Uncovered design dimensions: {missing}"

    # Verify every setup executes cleanly in isolation
    for t in tasks:
        td = Path(tempfile.mkdtemp(prefix=f"cp-gen-st-{t.id}-"))
        try:
            t.setup(td)
            # Every task must fail on empty ungrounded response (sanity check against vacuous pass!)
            empty_verdict = t.check(td, "", {"tool_calls": [], "successful_tool_calls": [], "custom_audit": {}})
            assert not empty_verdict.passed, f"Task {t.id} vacuously passed on empty output!"
        finally:
            shutil.rmtree(td, ignore_errors=True)


def main() -> int:
    asyncio.run(_verify_custom_tools())
    _verify_u08_frames()
    _verify_u17_unsat()
    _verify_suite_structure()
    print(json.dumps({
        "selftest": "PASSED",
        "known": len(KNOWN_TASKS),
        "variant": len(VARIANT_TASKS),
        "unseen": len(UNSEEN_TASKS),
        "total": len(KNOWN_TASKS) + len(VARIANT_TASKS) + len(UNSEEN_TASKS),
        "design_dims_covered": len(DESIGN_DIMS),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
