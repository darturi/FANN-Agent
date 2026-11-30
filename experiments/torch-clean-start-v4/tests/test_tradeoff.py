import pytest
from fannclean import tradeoff
from fannclean.core import FILTERS, MIXED_TIMING, Limits, prepare, write
from fannclean.engine import Engine, empty
from test_extension import WorkBackend


def test_budgeted_tradeoff_runs_all_phases(tmp_path):
    root = tmp_path / "run"
    rows = [
        {
            "group": str(g),
            "handle": f"{g}-{t}",
            "filter": t,
            "vector": [g, 1],
            "role": "development" if g < 12 else "test",
        }
        for g in range(14)
        for t in FILTERS
    ]
    task = prepare(
        root,
        rows,
        Limits(query_cap=10000, final_reserve=1000, bootstrap_draws=32),
        comparison={
            "arm": "scripted",
            "seed": 9,
            "initial_groups": 4,
            "screen_groups": 4,
            "followup_groups": 0,
            "development_only": True,
            "timing_design": MIXED_TIMING,
        },
    )
    groups = {}
    for r in task["queries"]:
        groups.setdefault(r["group"], {})[r["filter"]] = r["handle"]
    gs = list(groups.values())
    panels = {
        "fit": [h for g in gs[:4] for h in g.values()],
        "extra": [gs[4][-1]],
        "hard": [gs[5][-1]],
        "compare": [h for g in gs[6:10] for h in g.values()],
        "challenge": [g[-1] for g in gs[6:10]],
    }
    plan = {
        "panels": panels,
        "incumbent": empty(),
        "blocks": 2,
        "fit_loss_budget": 0.02,
        "relative_loss_budget": 0.03,
        "latency_reduction_target": 0.4,
    }
    write(root / "private/tradeoff-plan.json", plan)

    class Backend(WorkBackend):
        extra_features = {"frontier_gap": 0.1, "qualifying_count": 10}

    def execute(identity, payload, timeout):
        return Engine(root, Backend).process(identity, payload)

    result = tradeoff.run(root, execute)
    assert result["status"] == "development_target_supported"
    assert result["heldout_queries"] == 0
    assert len(result["requests"]) == 6
    assert result["quality"]["candidate:1"]["all"]["stops"] == 28
    plan["panels"]["hard"] = plan["panels"]["challenge"][:1]
    write(root / "private/tradeoff-plan.json", plan)
    with pytest.raises(ValueError, match="disjoint"):
        tradeoff.inspect(root)


def test_mean_relative_loss_and_controls():
    rows = [
        {
            "native_recall": 0.8,
            "recall": 0.7 if i == 0 else 0.8,
            "native_layer0_work": 100,
            "policy_layer0_work": 50,
            "count": 10,
            "native_count": 10,
            "exhausted": False,
            "fault": False,
            "checkpoint": 8,
        }
        for i in range(10)
    ]
    s = tradeoff.quality_summary(rows)
    assert s["relative_loss"] == pytest.approx(0.0125)
    assert s["absolute_loss"] == pytest.approx(0.01)
    s["relative_loss_ci95"] = [0, 0.032]
    p = {"relative_loss_budget": 0.03, "latency_reduction_target": 0.4}
    t = {
        "controls_pass": True,
        "families": {"candidate:1": {"all": {"ratio": 0.53, "ci95": [0.50, 0.55]}}},
    }
    q = {"candidate:1": {"all": s}}
    assert tradeoff.judge(p, q, t) == "development_point_target_met_intervals_cross_boundary"
    t["controls_pass"] = False
    assert tradeoff.judge(p, q, t) == "timing_inconclusive"
