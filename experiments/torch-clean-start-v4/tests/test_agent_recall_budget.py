import uuid

import pytest
from fannclean import breadth
from fannclean.comparison import bootstrap
from fannclean.controller import REPORT_KEYS, Controller
from fannclean.core import Limits, digest, prepare, read, write
from fannclean.engine import Engine
from fannclean.feedback import panel_quality
from fannclean.fit import fit_batch
from fannclean.search import qualified
from test_comparison import LocalFixtureClient, finalize, inputs, plan
from test_core_engine import SyntheticBackend, policy
from test_model_worker import active, authorize


def test_relative_mean_boundary_and_integrity():
    def row(native, policy, **overrides):
        return {
            "native_recall": native,
            "recall": policy,
            "native_count": 10,
            "count": 10,
            **overrides,
        }

    # Native mean 0.8, candidate mean 0.76. The mean of per-case ratios would differ.
    rows = [row(0.6, 0.50), row(1.0, 1.0), row(0.8, 0.78)]
    assert panel_quality(rows, 0.05)["relative_mean_recall_loss"] == pytest.approx(0.05)
    assert panel_quality(rows, 0.05)["quality_pass"]
    assert not panel_quality(rows, None)["quality_pass"]
    assert not panel_quality([*rows[:2], row(0.8, 0.7799)], 0.05)["quality_pass"]
    for defect in ({"count": 9}, {"fault": True}, {"exhausted": True}):
        assert not panel_quality([row(1, 1, **defect)], 0.05)["quality_pass"]
    assert not panel_quality([], 0.05)["quality_pass"]
    assert panel_quality([row(0, 0)], 0.05)["quality_pass"]
    assert panel_quality([row(0, 0)], 0.05)["relative_mean_recall_loss"] is None
    assert panel_quality([row(0.9, 0.7), row(0.7, 0.9)], 0.05)["quality_pass"]


def test_fit_ranks_work_within_the_mean_recall_budget():
    examples = []
    for group in range(100):
        for cp in (2, 4):
            lost = group % 4 == 0 and cp == 2
            examples.append(
                {
                    "run_id": "own",
                    "query_ordinal": len(examples) + 1,
                    "filter": -1,
                    "group": str(group),
                    "checkpoint": cp,
                    "features": {"checkpoint": cp, "layer0_distance_evaluations": cp},
                    "native_layer0_work": 10,
                    "native_recall": 1.0,
                    "label": {
                        "safe": not lost,
                        "count_preserving": True,
                        "recall": 0.9 if lost else 1.0,
                    },
                }
            )
    ranked = fit_batch(
        examples, run_id="own", checkpoints=[2, 4], features=["checkpoint"], max_loss=0.05
    )
    best = ranked[0]["all"]
    assert best["stops"] == 100 and best["observed_work_saved"] == 800
    assert best["recall_pass"] and best["relative_mean_recall_loss"] == pytest.approx(0.025)


@pytest.mark.parametrize("held_out_losses, passes", [(3, True), (4, False)])
def test_promotion_confirmation_freeze_and_held_out_gate(
    tmp_path, monkeypatch, held_out_losses, passes
):
    root = tmp_path / "stage"
    design = {
        **plan("agent", 7),
        "mode": "agent_revision",
        "breadth_first": True,
        "initial_groups": 2,
        "followup_groups": 0,
        "intermediate_groups": 2,
        "repair_groups": 4,
    }
    task = prepare(
        root,
        inputs(),
        Limits(query_cap=30000, final_reserve=2000, bootstrap_draws=32),
        comparison=design,
    )
    assert (
        task["max_relative_mean_recall_loss"]
        == read(root / "config.json")["max_relative_mean_recall_loss"]
        == 0.05
    )
    authorize(root)
    active(root)

    class Backend(SyntheticBackend):
        native = [[i, float(i)] for i in range(10)]

        def execute(self, case, family, **kwargs):
            r = super().execute(case, family, **kwargs)
            if r["checkpoint"] == 2:
                k = held_out_losses if case["role"] == "test" else 3
                r["output"] = self.native
                if case["filter"] == -1:
                    r["output"] = self.native[:-k] + [[10 + i, float(10 + i)] for i in range(k)]
            return r

    class Client(LocalFixtureClient):
        def action(self, payload):
            return Engine(self.root, Backend).process(uuid.uuid4().hex, payload)

    c = Controller(root, Client(root))
    start = bootstrap(c, c.comparison)
    candidate = policy("early", cp=2)
    monkeypatch.setattr(breadth, "opening_policies", lambda *_: [("early", candidate)])
    opening = breadth.opening(c)
    assert opening["intermediate_nominee"] == "c1" and opening["screened"][0]["failures"] > 0
    assert breadth.repair_parent(c) is None
    assert c.compact_state()["recent_candidates"][0]["intermediate_quality_pass"]

    def call(name, **args):
        return c.call(uuid.uuid4().hex, name, args)

    write(
        root / "agent/policies/other.json",
        policy("other", root=["gt", ["feature", "qualifying_count"], 1], cp=4),
    )
    call("screen_quality", policy_paths=["policies/other.json"])
    confirmed = call("confirm", candidate_id="c1")
    assert confirmed["full_quality"] and confirmed["quality_cases"] == 84
    assert qualified(c.state["candidates"]["c1"]["confirmation"], "candidate:0")
    assert (
        call(
            "finish",
            candidate_id="c1",
            report={k: "Measured on the full development panel." for k in REPORT_KEYS},
        )["status"]
        == "policy_frozen"
    )
    report = finalize(
        root,
        c.client,
        {
            **start,
            "run_id": c.run_id,
            "model_closed": True,
            "model_charged_usd": "0",
            "freeze_sha256": digest(read(root / "host/freeze.json")),
        },
    )
    held = report["cohorts"]["held_out"]
    score = held["quality"]["candidate:0"]
    assert score["relative_mean_recall_loss"] == pytest.approx(held_out_losses / 70)
    assert not score["strict_quality_pass"]
    assert held["qualified_agent_win"] == score["quality_pass"] == passes
