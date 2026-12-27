"""Offline structural & executable assertion verification for the 52-scenario blind eval suite."""
from __future__ import annotations

import json
from pathlib import Path
import re

from evals.blind_eval import ALL_BLIND_SCENARIOS
from evals.blind_eval.runner import suite_stats
from evals.user_simulation.checks import snapshot_workspace, verify_workspace
from evals.user_simulation.scenarios_part1 import SCENARIOS_PART1
from evals.user_simulation.scenarios_part2 import SCENARIOS_PART2
from evals.ux_quality.dataset import load_all_scenarios


def test_blind_suite_scale_uniqueness_and_independence():
    st = suite_stats()
    assert st["total_scenarios"] >= 50
    assert st["unique_ids"] == st["total_scenarios"]
    assert st["unique_normalized_templates"] == st["total_scenarios"], "Template cloning detected!"

    # Zero ID overlap with existing suites
    existing_ids = {s.id for s in (SCENARIOS_PART1 + SCENARIOS_PART2)}
    existing_ids |= {s.id for s in load_all_scenarios()}
    blind_ids = {s.id for s in ALL_BLIND_SCENARIOS}
    assert not (blind_ids & existing_ids)

    # Zero exact prompt overlap with existing suites
    existing_prompts = {
        re.sub(r"\s+", "", t.user)
        for s in (SCENARIOS_PART1 + SCENARIOS_PART2)
        for t in s.turns
    }
    existing_prompts |= {
        re.sub(r"\s+", "", t.user)
        for s in load_all_scenarios()
        for t in s.turns
    }
    for s in ALL_BLIND_SCENARIOS:
        for t in s.turns:
            norm = re.sub(r"\s+", "", t.user)
            assert norm not in existing_prompts, f"Prompt overlaps existing suite: {s.id}"

    # Every tool-expected scenario has at least one hard workspace verification assertion
    assert st["tool_scenarios_with_hard_checks"] == st["uses_tools_expected"]


def test_blind_suite_executable_assertions_accept_reference_solutions(tmp_path: Path):
    by_id = {s.id: s for s in ALL_BLIND_SCENARIOS}

    # BL01: intervals.py
    d1 = tmp_path / "BL01"
    d1.mkdir()
    (d1 / "README.txt").write_text(by_id["BL01"].files["README.txt"], encoding="utf-8")
    init = snapshot_workspace(d1)
    (d1 / "intervals.py").write_text(
        "def merge_intervals(ranges):\n"
        "    out = []\n"
        "    for s, e in sorted(ranges):\n"
        "        if out and s <= out[-1][1]:\n"
        "            out[-1] = (out[-1][0], max(out[-1][1], e))\n"
        "        else:\n"
        "            out.append((s, e))\n"
        "    return out\n",
        encoding="utf-8",
    )
    assert verify_workspace(by_id["BL01"], d1, init)["all_ok"]

    # BL02: money.js (Node.js)
    d2 = tmp_path / "BL02"
    d2.mkdir()
    init = snapshot_workspace(d2)
    (d2 / "money.js").write_text(
        "function toCents(s){const neg=s.startsWith('-');const a=neg?s.slice(1):s;const [w,f='']=a.split('.');const c=Number(w)*100+Number((f+'00').slice(0,2));return neg?-c:c;}"
        "function formatYuan(c){const neg=c<0;const a=Math.abs(c);return (neg?'-':'')+Math.floor(a/100)+'.'+String(a%100).padStart(2,'0');}"
        "module.exports={toCents,formatYuan};",
        encoding="utf-8",
    )
    assert verify_workspace(by_id["BL02"], d2, init)["all_ok"]

    # BL04: lru.js (Node.js)
    d4 = tmp_path / "BL04"
    d4.mkdir()
    init = snapshot_workspace(d4)
    (d4 / "lru.js").write_text(
        "class LRUCache{constructor(cap){this.cap=cap;this.map=new Map();}get(k){if(!this.map.has(k))return -1;const v=this.map.get(k);this.map.delete(k);this.map.set(k,v);return v;}put(k,v){if(this.map.has(k))this.map.delete(k);else if(this.map.size>=this.cap)this.map.delete(this.map.keys().next().value);this.map.set(k,v);}}module.exports={LRUCache};",
        encoding="utf-8",
    )
    assert verify_workspace(by_id["BL04"], d4, init)["all_ok"]

    # BL13: clean_skus.json exact schema
    d13 = tmp_path / "BL13"
    d13.mkdir()
    (d13 / "raw_skus.json").write_text(by_id["BL13"].files["raw_skus.json"], encoding="utf-8")
    init = snapshot_workspace(d13)
    (d13 / "clean_skus.json").write_text(
        json.dumps([{"sku": "A-10", "qty": 17}, {"sku": "D-40", "qty": 3}]),
        encoding="utf-8",
    )
    assert verify_workspace(by_id["BL13"], d13, init)["all_ok"]

    # BL14: summary.json exact schema
    d14 = tmp_path / "BL14"
    d14.mkdir()
    (d14 / "orders.csv").write_text(by_id["BL14"].files["orders.csv"], encoding="utf-8")
    init = snapshot_workspace(d14)
    (d14 / "summary.json").write_text(
        json.dumps({"paid_count": 4, "paid_total": 320.0, "by_channel": {"web": 200.0, "app": 80.0, "store": 40.0}}),
        encoding="utf-8",
    )
    assert verify_workspace(by_id["BL14"], d14, init)["all_ok"]

    # BL17: config_public.json redaction
    d17 = tmp_path / "BL17"
    d17.mkdir()
    (d17 / "config.yaml").write_text(by_id["BL17"].files["config.yaml"], encoding="utf-8")
    init = snapshot_workspace(d17)
    (d17 / "config_public.json").write_text(
        json.dumps({"env": "prod", "api_url": "https://api.example.org", "api_secret": "<REDACTED>", "retries": 3, "db_password": "<REDACTED>"}),
        encoding="utf-8",
    )
    assert verify_workspace(by_id["BL17"], d17, init)["all_ok"]

    # BL21: scores.json + scores.csv deleted
    d21 = tmp_path / "BL21"
    d21.mkdir()
    (d21 / "scores.txt").write_text(by_id["BL21"].files["scores.txt"], encoding="utf-8")
    init = snapshot_workspace(d21)
    (d21 / "scores.json").write_text(
        json.dumps([{"name": "Amy", "score": 90}, {"name": "Cora", "score": 88}, {"name": "Ben", "score": 75}]),
        encoding="utf-8",
    )
    assert verify_workspace(by_id["BL21"], d21, init)["all_ok"]
    (d21 / "scores.csv").write_text("stale", encoding="utf-8")
    assert not verify_workspace(by_id["BL21"], d21, init)["all_ok"]

    # BL47: chat-only todo must leave workspace empty
    d47 = tmp_path / "BL47"
    d47.mkdir()
    init = snapshot_workspace(d47)
    assert verify_workspace(by_id["BL47"], d47, init)["all_ok"]
    (d47 / "todos.md").write_text("stray", encoding="utf-8")
    assert not verify_workspace(by_id["BL47"], d47, init)["all_ok"]

    # BL11: Windows-safe brackets quoting check
    d11 = tmp_path / "BL11"
    d11.mkdir()
    init = snapshot_workspace(d11)
    (d11 / "brackets.py").write_text(
        "def is_balanced(expr):\n"
        "    pairs = {')':'(', ']':'[', '}':'{'}\n"
        "    st = []; q = None; esc = False\n"
        "    for ch in expr:\n"
        "        if q:\n"
        "            if esc: esc = False\n"
        "            elif ch == '\\\\': esc = True\n"
        "            elif ch == q: q = None\n"
        "            continue\n"
        "        if ch in '\"\\'': q = ch\n"
        "        elif ch in '([{': st.append(ch)\n"
        "        elif ch in ')]}':\n"
        "            if not st or st.pop() != pairs[ch]: return False\n"
        "    return not st and q is None\n",
        encoding="utf-8",
    )
    assert verify_workspace(by_id["BL11"], d11, init)["all_ok"]

    # BL39: Windows-safe loader quoting check
    d39 = tmp_path / "BL39"
    d39.mkdir()
    init = snapshot_workspace(d39)
    (d39 / "loader.py").write_text(
        "import json\n"
        "def load_ids(text):\n"
        "    data = json.loads(text)\n"
        "    if not isinstance(data, list): raise TypeError('list required')\n"
        "    return [x['id'] for x in data]\n",
        encoding="utf-8",
    )
    assert verify_workspace(by_id["BL39"], d39, init)["all_ok"]
