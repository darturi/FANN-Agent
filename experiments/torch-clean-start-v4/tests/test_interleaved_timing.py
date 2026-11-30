import copy
import uuid
from collections import Counter

import pytest
from fannclean.core import FILTERS, MIXED_TIMING, Limits, digest, prepare, read, write
from fannclean.engine import Engine
from fannclean.report import analyze
from fannclean.timing import measure, summarize
from test_comparison import inputs, plan
from test_core_engine import SyntheticBackend, policy


def test_mixed_order_balances_filters_separates_vectors_and_recovers_known_effects():
    # Seventeen vectors exercises the two unequal batches (8 and 9).
    cases = [
        dict(handle=f"{g}/{t}", group=g, role="development", filter=t)
        for g in range(17)
        for t in (-1, 108)
    ]
    calls = []

    def execute(case, family, reader):
        calls.append((case["group"], family, reader))
        # Immediate repeats would overwhelm the injected two-percent gain.
        warm = len(calls) > 1 and calls[-2][0] == case["group"]
        latency = 8000 if warm else 10000
        return {
            "request_ns": latency * (0.98 if family == "candidate:0" else 1),
            "query_ordinal": len(calls),
        }

    arms = ["clone", "empty", "matched:0", "candidate:0"]
    rows = measure(cases, lambda _: arms, execute, 1123, 3, design=MIXED_TIMING)
    samples = [r for r in rows if r["phase"] == "sample"]
    directions = Counter()
    for r in samples:
        a, b = sorted((r["query_ordinal"] - 1, r["native_ordinal"] - 1))
        between = {v for v, _, _ in calls[a + 1 : b]}
        assert len(between) == r["intervening_vectors"] == b - a - 1
        assert r["group"] not in between and len(between) in (7, 8)
        assert calls[a][2] == calls[b][2] == r["reader"]
        directions[r["family"], r["filter"], r["block"], r["pair_order"][0] == "native"] += 1
    assert set(directions.values()) == {8, 9}
    report = summarize(rows, draws=128)
    assert report["controls_pass"]
    assert report["control_order"]["clone"]["second_over_first"] == 1
    assert report["families"]["candidate:0"]["all"]["ratio"] == pytest.approx(0.98)
    assert report["families"]["candidate:0"]["matched"]["ratio"] == pytest.approx(0.98)
    biased = copy.deepcopy(samples)
    for r in biased:
        if r["family"] == "clone":
            later = "request_ns" if r["pair_order"][0] == "native" else "native_ns"
            r[later] *= 0.98
    estimate = summarize(biased, draws=128)
    assert abs(estimate["families"]["clone"]["all"]["ratio"] - 1) < 0.001
    assert estimate["small_effect_controls"]["clone_second_over_first"]["ratio"] == pytest.approx(
        0.98
    )
    assert not estimate["controls_pass"]
    corrupted = copy.deepcopy(samples)
    corrupted[0]["intervening_vectors"] += 1
    with pytest.raises(ValueError, match="spacing"):
        summarize(corrupted)
    corrupted[0]["measurement_design"] = "adjacent_randomized_pair_v1"
    with pytest.raises(ValueError, match="pool"):
        summarize(corrupted)


def test_sealed_design_reaches_native_screen_with_existing_budget(tmp_path):
    root = tmp_path / "mixed"
    cases = inputs()
    task = prepare(
        root,
        cases,
        Limits(bootstrap_draws=64),
        comparison={
            **plan("agent", 7),
            "timing_design": MIXED_TIMING,
        },
    )
    engine = Engine(root, SyntheticBackend)
    handles = [r["handle"] for r in task["queries"]]
    request = {"kind": "screen", "handles": handles, "blocks": 2, "policies": [policy()]}
    _, bound = engine.request_bound(request)
    result = engine.process(uuid.uuid4().hex, request)
    assert result["timing"]["measurement_design"] == MIXED_TIMING
    assert result["ledger"]["charged"] <= bound
    assert set(result["timing"]["families"]["clone"]) == {"all", *map(str, FILTERS)}


def test_predeclared_final_blocks_are_reserved_executed_and_checked(tmp_path):
    root = tmp_path / "final"
    design = {**plan("agent", 7), "timing_design": MIXED_TIMING, "final_blocks": 4}
    cases = inputs()
    ntest = sum(r["role"] == "test" for r in cases)
    worst = ntest * 4 + 4 * (ntest * 9 + 5 * len(FILTERS))
    with pytest.raises(ValueError, match="reserved queries"):
        prepare(root, cases, Limits(final_reserve=worst - 1), comparison=design)
    setup = prepare(root, cases, Limits(final_reserve=worst, bootstrap_draws=64), comparison=design)
    engine = Engine(root, SyntheticBackend)
    request = {"kind": "final", "handles": [], "blocks": 4, "policies": [policy()]}
    freeze = {
        "run_id": setup["run_id"],
        "policy": policy(),
        "disposition": {"status": "policy_frozen"},
    }
    manifest = {"freeze": freeze, "comparison": {"agent_freeze_sha256": digest(freeze)}}
    with pytest.raises(ValueError, match="sealed schedule"):
        engine.request_bound({**request, "blocks": 2})
    assert engine.request_bound(request)[1] == worst
    identity = uuid.uuid4().hex
    assert engine.process(identity, request, manifest)["final_complete"]
    timing = analyze(root, manifest)["cohorts"]["held_out"]["timing"]
    assert timing["families"]["candidate:0"]["all"]["blocks"] == 4
    evidence = root / "private/requests" / identity / "timing.json"
    write(evidence, [r for r in read(evidence) if r["block"] != 3])
    with pytest.raises(ValueError, match="incomplete"):
        analyze(root, manifest)
