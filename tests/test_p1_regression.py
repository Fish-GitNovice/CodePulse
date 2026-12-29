"""Cross-component regressions for config, discovery and quantitative evidence."""

import asyncio
import itertools
import json
import random
import subprocess

import pytest
import yaml

from codepulse import config, config_secrets
from codepulse.agent import Agent
from codepulse.agent.decision_evidence import (
    Option,
    certificate,
    evidence_table,
    quantity_recall,
    read_table,
    solve,
)
from codepulse.agent.progress import StallPolicy, ToolProgress
from codepulse.agent.types import PlanMode
from codepulse.conversation import Conversation
from codepulse.llm import Message, ToolCallComplete, ToolResultBlock, ToolUseBlock
from codepulse.tool import new_default_registry
from codepulse.tool.base import Result
from codepulse.tool.search import ScanBudget, iter_files


def test_migrate_seals_every_connection_and_preserves_reference(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "user"))
    f = tmp_path / "old.yaml"
    original = dict(
        name="trial",
        protocol="openai",
        api_key="test-private-value",
        model="small",
        base_url="https://example.org",
        headers={"Authorization": "Bearer " + chr(36) + "{REF}"},
        params={"payload": [{"extra_headers": {"X-API-Key": "other-private-value"}}]},
    )
    server = dict(type="stdio", command="echo", env={"MY_TOKEN": "mcp-private-value"})
    data = {"providers": [original], "mcp_servers": {"ext": server}}
    f.write_text(yaml.safe_dump(data), encoding="utf8")
    assert len(config._plaintext_secret_fields(data)) == 3
    assert config_secrets.migrate(f)
    raw = f.read_text(encoding="utf8")
    assert "private-value" not in raw and "REF" in raw
    assert not config_secrets.migrate(f) and raw == f.read_text(encoding="utf8")
    saved = yaml.safe_load(raw)
    entry = saved["providers"][0]
    assert config_secrets.open_provider(f, entry) == original
    assert config_secrets.open_server(f, "ext", saved["mcp_servers"]["ext"]) == server
    assert not config._plaintext_secret_fields(saved)
    for path, row in (
        (tmp_path / "copy.yaml", entry),
        (f, dict(entry, base_url="https://example.net")),
        (f, dict(entry, api_key=entry["api_key"][:-4] + "xxxx")),
    ):
        with pytest.raises(config.ConfigError) as exc:
            config_secrets.open_provider(path, row)
        assert "private-value" not in str(exc.value)
    with pytest.raises(config.ConfigError):
        config_secrets.open_server(f, "another", saved["mcp_servers"]["ext"])


def test_vault_failure_is_nonmutating(tmp_path, monkeypatch):
    f = tmp_path / "old.yaml"
    f.write_text("providers: [{api_key: placeholder-for-test}]", encoding="utf8")
    saved = f.read_bytes()

    def fail():
        raise OSError("disconnected")

    monkeypatch.setattr(config_secrets, "_vault", fail)
    with pytest.raises(config.ConfigError):
        config_secrets.migrate(f)
    assert saved == f.read_bytes()


def test_real_save_reload_and_project_trust_gate(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "profile"))
    path = config.project_config_path(tmp_path)
    config.save_providers(
        tmp_path,
        [config.ProviderConfig("gateway", "openai", "local-private-value", "small", base_url="https://example.org")],
        config_path=path,
    )
    assert "local-private-value" not in path.read_text(encoding="utf8")
    assert config.load_effective(tmp_path).providers[0].api_key == "local-private-value"
    monkeypatch.setattr(config_secrets, "_vault", lambda: pytest.fail("untrusted routing reached vault"))
    cfg = config.load(path, project_root=tmp_path, trust_path=tmp_path / "empty.yaml")
    assert cfg.providers[0].untrusted and not cfg.providers[0].api_key


def test_nested_workspace_does_not_inherit_parent_exclusion_or_publish_into_cache(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("generated/\n", encoding="utf8")
    w = tmp_path / "generated" / "work"
    d = w / "boxes"
    d.mkdir(parents=True)
    (w / ".gitignore").write_text("*.log\n!public.log\n", encoding="utf8")
    for name in ("private.log", "public.log", "records.csv", ".env"):
        (d / name).write_text("sample", encoding="utf8")

    def visible(path, workspace):
        return {p.name for p in iter_files(path, budget=ScanBudget(workspace=workspace))}

    assert not visible(w, tmp_path)
    assert visible(w, w) - {".gitignore"} == {"public.log", "records.csv"}
    assert visible(d, w) == {"public.log", "records.csv"}
    assert not visible(w, tmp_path)


def test_variant_empty_queries_count_and_new_evidence_resets():
    p = ToolProgress(StallPolicy.with_limits(discovery_rounds=3))
    for i in range(3):
        p.observe([ToolCallComplete(str(i), "find", {"pattern": f"p{i}"})], [ToolResultBlock(str(i), "未找到匹配文件")])
    assert p.discovery_exhausted and not p.stalled
    p.observe([ToolCallComplete("4", "read", {"path": "new"})], [ToolResultBlock("4", "new evidence")])
    assert p.discovery_misses == p.discovery_rounds == 0 and not p.stalled
    for i in range(10):
        p.observe([ToolCallComplete(str(i), "read", {"path": str(i)})], [ToolResultBlock(str(i), "same valid data")])
    assert not p.stalled


@pytest.mark.parametrize("successful", [False, True])
def test_discovery_batch_receipts_and_limits(tmp_path, successful):
    class Offline:
        name = model = "offline"
        context_window = 128000

    agent = Agent(
        Offline(),
        new_default_registry(tmp_path),
        "system",
        max_parallel_tools=1,
        stall_policy=StallPolicy.with_limits(discovery_misses=4),
    )
    calls = [ToolCallComplete(str(i), "read", {"path": str(i)}) for i in range(30)]
    dispatched, receipts = [], []

    async def execute(call, *args, **kwargs):
        dispatched.append(call.tool_id)
        return Result("found" if successful else "missing", not successful)

    agent._execute_one = execute

    async def collect():
        return [
            r
            async for c, r in agent._execute(
                calls, PlanMode.NORMAL, Conversation(), on_complete=lambda c, r: receipts.append(c.tool_id)
            )
            if isinstance(r, Result)
        ]

    results = asyncio.run(collect())
    assert len(results) == len(set(receipts)) == len(calls)
    assert len(dispatched) == (30 if successful else 4)
    assert sum(r.code == "discovery_budget" for r in results) == (0 if successful else 26)


def test_score_certificate_against_independent_permutation_oracle():
    rng = random.Random(7329)
    for _ in range(35):
        data = [
            Option(
                str(i),
                rng.randint(1, 4),
                rng.randint(1, 9),
                rng.randint(3, 12),
                frozenset({"1"}) if i == 4 else frozenset(),
            )
            for i in range(6)
        ]
        cap = rng.randrange(5, 13)
        values = []
        for n in range(7):
            for seq in itertools.permutations(data, n):
                names = tuple(x.name for x in seq)
                if {"0", "3"}.issubset(names):
                    continue
                if any(
                    not x.requires.issubset(names[:i]) or sum(t.cost for t in seq[: i + 1]) > min(cap, x.due)
                    for i, x in enumerate(seq)
                ):
                    continue
                values.append((sum(t.benefit for t in seq), names))
        ref = min(values, key=lambda it: (-it[0], it[1]))
        result = solve(data, cap, [["0", "3"]], True)
        assert (result["best"], result["first"]) == ref
        assert result["ties"] == sum(v == ref[0] for v, _ in values)
        assert result["sequences"] == len(values) - 1
        assert result["by_size"] == [
            max(v for v, p in values if len(p) == n) for n in range(1, 1 + max(len(p) for _, p in values))
        ]


def test_proof_only_uses_grounded_rows_and_constraints():
    raw = "1\tpart,time,price\n2\tred,6,13\n3\tblue,5,12\n4\tgold,3,9"
    rows = read_table(raw)
    schema = dict(capacity=8, ordered=False, id="part", cost="time", benefit="price", depends=[], excludes=[])
    goal = "预算8，求最高总价格并证明"
    assert json.loads(certificate(rows, schema, goal))["first"] == ["blue", "gold"]
    for change in (dict(capacity=15), dict(cost="missing"), dict(excludes=[["red", "gold"]])):
        with pytest.raises(ValueError):
            certificate(rows, dict(schema, **change), goal)
    h = [
        Message("user", goal),
        Message("assistant", "", tool_uses=[ToolUseBlock("1", "read")]),
        Message("user", "", tool_results=[ToolResultBlock("1", raw)]),
    ]
    assert evidence_table(goal, h) == rows
    assert evidence_table("读取表格", h) is None
    assert evidence_table(goal, h + [Message("user", "change")]) is None
    h[-1].tool_results[0].is_error = True
    assert evidence_table(goal, h) is None


def test_independent_quantities_and_correction():
    h = [
        Message("user", "青莲仓还剩多少？"),
        Message("assistant", "92"),
        Message("user", "绿林仓库存多少？"),
        Message("assistant", "47"),
    ]

    def recall(q):
        return quantity_recall(h + [Message("user", q)], q)

    assert "92-17=75" in recall("青莲仓发走17箱，余额多少？")
    assert "47+35=82" in recall("绿林仓收到35箱，余量多少？")
    assert "=" not in recall("青莲仓更正为12箱，余额多少？")
    assert "=" not in recall("另一仓新增8箱，库存多少？")
    assert "=" not in recall("绿林仓新增2.5公斤，余量多少？")
    h += [Message("user", "青莲仓封存一批，数量待核"), Message("assistant", "知道了")]
    assert "=" not in recall("青莲仓新增8箱，余量多少？")


def test_variable_expense_counts_and_changed_ceiling():
    h = [Message("user", "按 服务费/可用余额/税款 顺序回复。"), Message("assistant", "51/382/11")]
    q = "额度提高40元，购入4份材料单价13元，另支出9元，可用金额多少？"
    assert "382+40-52-9=361" in quantity_recall(h + [Message("user", q)], q)
    changed = "额度提高40元，另有一笔38元存疑，可用金额多少？"
    assert "=" not in quantity_recall(h + [Message("user", changed)], changed)


def test_write_consistency_is_independent_of_field_names():
    from codepulse.agent.decision_evidence import inconsistent_plan

    report = json.dumps(dict(first=["blue", "red"], completion_times=[4, 8], cost=8))
    assert inconsistent_plan(report, '{"items":["red","blue"],"finishes":[4,8]}')
    assert inconsistent_plan(report, '{"ids":["blue","red"],"ends":[5,8]}')
    assert not inconsistent_plan(report, '{"order":["blue","red"],"times":[4,8]}')
    assert not inconsistent_plan(report, '{"other":["yellow","pink"]}')
    assert not inconsistent_plan(report, "free form")


def test_timed_out_probe_never_counts_as_a_complete_empty_search(tmp_path, monkeypatch):
    from codepulse.tool import search

    (tmp_path / ".git").mkdir()
    workspace = tmp_path / "data"
    workspace.mkdir()
    calls = []

    def timeout(*args, **kwargs):
        calls.append(args[0])
        raise subprocess.TimeoutExpired("git", 2)

    monkeypatch.setattr(search.subprocess, "run", timeout)
    budget = ScanBudget(workspace=workspace)
    assert not list(iter_files(workspace, budget=budget))
    receipt = budget.annotate(Result("未找到匹配文件"))
    assert receipt.is_error and receipt.code == "search_incomplete" and len(calls) == 2


def test_no_certificate_for_partial_or_oversized_table():
    goal = "预算8，求最高总价格并证明"
    raw = "p,t,v\nred,2,9\nblue,1,3"
    h = [
        Message("user", goal),
        Message("assistant", "", tool_uses=[ToolUseBlock("a", "read", {"limit": 3})]),
        Message("user", "", tool_results=[ToolResultBlock("a", raw)]),
    ]
    assert evidence_table(goal, h) is None
    assert read_table(raw + "\nblack,4,3" * 20) is None


def test_mcp_server_secret_roundtrip_and_disabled_state(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEPULSE_HOME", str(tmp_path / "private"))
    spec = {
        "type": "http",
        "url": "https://example.org/mcp",
        "enabled": False,
        "headers": {"Authorization": "Bearer test-private-header"},
    }
    config.upsert_mcp_server(tmp_path, "reports", spec)
    assert "test-private-header" not in (tmp_path / ".codepulse.yaml").read_text(encoding="utf8")
    assert not config.load_mcp_servers(tmp_path, include_plugins=False)
    servers = config.load_mcp_servers(tmp_path, include_plugins=False, include_disabled=True)
    assert len(servers) == 1 and servers[0].headers == spec["headers"]


def test_lookup_confusion_requires_disjoint_domains_and_cross_table_join():
    from codepulse.agent.decision_evidence import swapped_lookup

    calls = [ToolUseBlock("a", "read"), ToolUseBlock("b", "read")]
    results = [
        ToolResultBlock("a", "sku,color\nS8,blue\nS9,blue\nS4,gold"),
        ToolResultBlock("b", "unit,sku,count\nc,S9,1\nd,S4,3"),
    ]
    h = [
        Message("user", "按颜色汇总"),
        Message("assistant", "", tool_uses=calls),
        Message("user", "", tool_results=results),
    ]
    assert swapped_lookup(h, "color,count\nS9,1\nS4,3")
    assert not swapped_lookup(h, "color,count\nblue,1\ngold,3")
    assert not swapped_lookup(h, "sku,count\nS9,1\nS4,3")
    results.pop()
    assert not swapped_lookup(h, "color,count\nS9,1\nS4,3")


def test_retry_drops_partial_paths_and_isolates_cached_workspaces(tmp_path, monkeypatch):
    from codepulse.tool import search

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("scratch/\n", encoding="utf8")
    workspace = tmp_path / "scratch"
    nested = workspace / "nested"
    nested.mkdir(parents=True)
    (workspace / ".gitignore").write_text("*.skip\n", encoding="utf8")
    for file in ["data.skip", "real.txt"]:
        (nested / file).write_text("present", encoding="utf8")
    original = search.subprocess.run
    scans = []

    def transient(argv, **kwargs):
        if "ls-files" in argv:
            scans.append(argv)
            if len(scans) == 1:
                kwargs["stdout"].write(b"data.skip\0")
                raise subprocess.TimeoutExpired("git", 5)
        return original(argv, **kwargs)

    monkeypatch.setattr(search.subprocess, "run", transient)

    def names(scope):
        return {p.name for p in iter_files(nested, budget=ScanBudget(workspace=scope))}

    assert names(workspace) == {"real.txt"}
    assert names(workspace) == {"real.txt"}
    assert len(scans) == 2
    assert names(nested) == {"real.txt", "data.skip"}
    assert names(workspace) == {"real.txt"}
    (workspace / ".gitignore").write_text("*.txt\n", encoding="utf8")
    assert names(workspace) == {"data.skip"}


def test_second_look_is_confined_to_quantitative_discrepancies():
    from codepulse.agent.decision_evidence import review_quantities

    note = "同口径则余额 310+42=352。"
    assert review_quantities("42", note, "")
    assert not review_quantities("352", note, "")
    assert not review_quantities("310/352", note, "")
    evidence = json.dumps({"best": 17, "by_size": [9, 17], "proof": "两层收益上界"})
    assert review_quantities("最高17，故最优。", "", evidence)
    assert not review_quantities("逐层展开，选1至2项上限依次为9和17。", "", evidence)
    assert not review_quantities("约束不符，无法证明17最优。", "", evidence)
