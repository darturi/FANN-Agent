import uuid
from copy import deepcopy

import pytest
from fannclean import branch
from fannclean.core import FILTERS, MIXED_TIMING, Limits, digest, prepare, read, write
from fannclean.engine import Engine, empty
from fannclean.extension import choose_panels, learn, paired_quality, predicate
from test_core_engine import SyntheticBackend

from fannagent.api.broad_policy import FEATURES, Executable, compile_graph, start


class WorkBackend(SyntheticBackend):
    """Exercise normal acquisition, first-stop execution, quality and interleaved timing."""

    unsafe = set()
    control_ratio = 1
    extra_features = {}

    def __init__(self, programs, directory):
        super().__init__(programs, directory)
        self.graphs = {k: compile_graph(p) for k, (p, _) in programs.items()}

    def execute(self, case, family, *, reader=0, audit=False, checkpoint=None):
        work, cp, frames = 1000, 0, []
        name = predicate(case["filter"])
        if family == "forced":
            cp = checkpoint
        elif family in self.programs:
            policy, force = self.programs[family]
            graph = self.graphs[family]
            vm, state = Executable(graph), start(graph)
            for pt in policy["programs"].get(name, {}).get("checkpoints", []):
                values = dict.fromkeys(FEATURES)
                values.update(
                    checkpoint=pt, layer0_distance_evaluations=5 * pt, frontier_distance=0.25
                )
                values.update(self.extra_features)
                if audit:
                    frames.append({"checkpoint": pt, "values": [values[f] for f in FEATURES]})
                if vm.step(name, pt, values, state) and not force:
                    cp = pt
                    break
        output = self.native
        if cp:
            work = 5 * cp
            if case["handle"] in self.unsafe:
                output = [[99, 0.9]]
        ns = work * (self.control_ratio if family == "clone" else 1)
        return {
            "output": output,
            "checkpoint": cp,
            "request_ns": ns,
            "frames": frames,
            "fault": False,
            "exhausted": False,
            "layer0_work": work,
        }


def setup(root):
    rows = [
        {
            "handle": f"{g}-{t}",
            "group": str(g),
            "filter": t,
            "vector": [1, g],
            "role": "development" if g < 48 else "test",
        }
        for g in range(50)
        for t in FILTERS
    ]
    task = prepare(
        root,
        rows,
        Limits(query_cap=20000, final_reserve=1000, bootstrap_draws=32),
        comparison={
            "arm": "scripted",
            "seed": 9,
            "initial_groups": 28,
            "screen_groups": 8,
            "followup_groups": 0,
            "development_only": True,
            "timing_design": MIXED_TIMING,
        },
    )
    panels = choose_panels(task["queries"], set(), 42, -1, 28, 8)
    parent = {
        **empty(),
        "programs": {"votes108": {"checkpoints": [64], "root": True, "updates": {}}},
    }
    write(
        root / "private/extension-plan.json",
        {
            "incumbent": parent,
            "incumbent_sha256": digest(parent),
            "filter": -1,
            "blocks": 2,
            "panels": panels,
        },
    )
    return parent, panels


@pytest.mark.parametrize("outcome", ["pass", "unsafe", "controls", "no_rule"])
def test_external_experiment_normal_engine_and_gates(tmp_path, outcome):
    root = tmp_path / "stage"
    parent, panels = setup(root)
    sealed = deepcopy(parent)
    assert branch.inspect(root)["fit_groups"] == 28
    assert not (root / "private/query-ledger.json").exists()

    class Backend(WorkBackend):
        unsafe = (
            set(panels["compare"][:1])
            if outcome == "unsafe"
            else set(panels["fit"])
            if outcome == "no_rule"
            else set()
        )
        control_ratio = 2 if outcome == "controls" else 1

    def execute(identity, payload, *, timeout):
        return Engine(root, Backend).process(identity, payload)

    result = branch.run(root, execute)
    assert read(root / "private/extension-plan.json")["incumbent"] == sealed
    assert result["heldout_queries"] == 0
    if outcome == "no_rule":
        assert result["status"] == "no_eligible_rule" and len(result["requests"]) == 1
        return
    selection = read(root / "host/branch/selection.json")
    assert selection["selected"]["observed_work_saved"] == 28 * (1000 - 5 * 32)
    quality = result["quality"]["all"]
    assert quality["retained_safe_stops"] == 8 and quality["lost_safe_stops"] == 0
    if outcome == "unsafe":
        assert result["status"] == "failed_paired_quality_or_work"
        assert quality["extension_recall_losses"] == quality["extension_count_losses"] == 1
        assert "finalist_timing" not in result["requests"]
    else:
        assert quality["gained_safe_stops"] == 8
        assert quality["incremental_distance_evaluations_saved"] == 8 * (1000 - 5 * 32)
        assert (
            result["timing"]["forced_continuation_extension_over_incumbent_on_target"]["ratio"] == 1
        )
        assert result["status"] == (
            "incremental_development_speedup"
            if outcome == "pass"
            else "development_timing_inconclusive"
        )
    with pytest.raises(FileExistsError):
        branch.run(root, execute)


def test_reject_overlap_protected_budget_and_missing_work(tmp_path):
    root = tmp_path / "stage"
    _, panels = setup(root)
    engine = Engine(root, WorkBackend)
    with pytest.raises(ValueError, match="development-only"):
        engine.request_bound({"kind": "final"})
    path = root / "private/extension-plan.json"
    plan = read(path)
    plan["panels"]["fit"][0] = panels["compare"][0]
    write(path, plan)
    with pytest.raises(ValueError, match="disjoint"):
        branch.inspect(root)
    plan["panels"] = panels
    write(path, plan)
    cfg = read(root / "config.json")
    cfg["limits"]["query_cap"] = 1200
    write(root / "config.json", cfg)
    with pytest.raises(ValueError, match="reserve"):
        branch.inspect(root)
    from fannclean.extension import acquisition

    result = engine.process(uuid.uuid4().hex, acquisition(panels["fit"]))
    result["evidence"][0].pop("native_layer0_work")
    with pytest.raises(ValueError, match="terminal work"):
        learn(plan["incumbent"], -1, result, panels["fit"])
    with pytest.raises(ValueError, match="incomplete"):
        paired_quality([], panels["compare"], -1)


def test_clean_agent_extends_only_its_measured_incumbent(tmp_path):
    from fannclean.controller import Controller
    from test_comparison import LocalFixtureClient
    from test_model_worker import active

    root = tmp_path / "episode"
    rows = [
        {
            "handle": f"{g}-{t}",
            "group": str(g),
            "filter": t,
            "vector": [1, g],
            "role": "development" if g < 100 else "test",
        }
        for g in range(102)
        for t in FILTERS
    ]
    prepare(
        root,
        rows,
        Limits(query_cap=60000, final_reserve=1000, bootstrap_draws=32),
        comparison={
            "arm": "agent",
            "seed": 7,
            "mode": "agent_revision",
            "breadth_first": True,
            "initial_groups": 2,
            "followup_groups": 0,
            "screen_groups": 2,
            "repair_groups": 4,
            "intermediate_groups": 4,
        },
    )
    write(root / "deployment.json", {"research_image": "sha256:" + "a" * 64})
    active(root)

    class Client(LocalFixtureClient):
        def action(self, payload):
            return Engine(root, WorkBackend).process(uuid.uuid4().hex, payload)

    c = Controller(root, Client(root))
    c.call(
        "plan",
        "plan_search",
        {
            "plan": "Acquire prefixes on fresh development vectors and compare safe work "
            "on disjoint groups. Reserve confirmation budget."
        },
    )
    parent = {
        **empty(),
        "programs": {"votes108": {"checkpoints": [64], "root": True, "updates": {}}},
    }
    path = "policies/from-this-episode.json"
    write(root / "agent" / path, parent)
    cid = c.call("open", "screen_quality", {"policy_paths": [path]})["candidate_ids"][0]
    args = {"candidate_id": cid, "filter": -1}
    assert "intermediate" in c.call("early", "extend_incumbent", args)["error"]
    c.call("check", "confirm_intermediate", {"candidate_id": cid})
    measured = set(c.state["measured_groups"])
    extension = c.call("extend", "extend_incumbent", args)
    assert extension["paired_quality"]["advance_to_timing"]
    assert c.state["candidates"][cid]["policy"] == parent
    assert (
        c.state["candidates"][extension["candidate_id"]]["policy"]["programs"]["votes108"]
        == parent["programs"]["votes108"]
    )
    assert len(set(c.state["measured_groups"]) - measured) == 80
    assert c.call("extend", "extend_incumbent", args) == extension
