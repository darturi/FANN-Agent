import json
import uuid

import pytest
from fannclean import model, worker
from fannclean.comparison import FIRST_SCREEN_CALL_LIMIT, INDEPENDENT_MODE, panel_groups
from fannclean.controller import REPORT_KEYS
from fannclean.core import Limits, digest, prepare, read
from fannclean.engine import Engine, empty
from test_comparison import LocalFixtureClient, inputs, tool
from test_core_engine import SyntheticBackend, policy
from test_model_worker import StubProvider, active, authorize


def fresh(
    root,
    *,
    target_freeze=False,
    diagnostic_controls=False,
    discovery_guidance=False,
    target_free=False,
    share=1,
    with_reference=True,
):
    reference = policy("withheld-fixture-reference", cp=2)
    design = dict(
        arm="agent",
        mode=INDEPENDENT_MODE,
        seed=7,
        initial_groups=0,
        followup_groups=0,
        screen_groups=2,
        intermediate_groups=2,
        repair_groups=2,
        latency_reduction_target=0.40,
        timing_design="interleaved_vectors_v2",
        reference_policy_sha256=digest(reference),
    )
    if target_freeze:
        design["freeze_on_development_target"] = True
    if target_free:
        design.pop("latency_reduction_target")
    if share != 1:
        design["optimizable_latency_share"] = share
    if not with_reference:
        design.pop("reference_policy_sha256")
    if diagnostic_controls:
        design["per_filter_timing_margin"] = 0.05
    if discovery_guidance:
        design["discovery_guidance"] = True
    task = prepare(
        root,
        inputs(),
        Limits(final_reserve=4000, query_cap=20000, bootstrap_draws=64),
        comparison=design,
    )
    authorize(root)
    active(root)
    return task, reference


@pytest.mark.parametrize("with_reference", [False, True])
@pytest.mark.parametrize("budget_exit", [False, True])
def test_target_free_freezes_small_gain_and_keeps_best_confirmed_policy(
    tmp_path, with_reference, budget_exit
):
    root = tmp_path / "target-free"
    task, reference = fresh(
        root,
        target_free=True,
        share=0.10,
        diagnostic_controls=True,
        with_reference=with_reference,
    )
    assert "minimum_structures" not in task["limits"]

    class VariedTiming(SyntheticBackend):
        def execute(self, case, family, **kwargs):
            result = super().execute(case, family, **kwargs)
            if family == "candidate:0" and self.programs[family][0]["name"] == "slower":
                result["request_ns"] *= 1.10
            return result

    class Fixture(LocalFixtureClient):
        def action(self, payload):
            return Engine(self.root, VariedTiming).process(uuid.uuid4().hex, payload)

        def status(self):
            status = super().status()
            if budget_exit and any(self.root.glob("private/requests/*/timing.json")):
                if (
                    read(self.root / "host/search.json")["candidates"]
                    .get("c2", {})
                    .get("confirmation")
                ):
                    status["discovery_seconds_remaining"] = 60
            return status

    faster, slower = policy("faster"), policy("slower")
    report = {
        key: "Measured comparably on the development panel with passing controls."
        for key in REPORT_KEYS
    }
    replies = [
        tool(
            0,
            "plan_search",
            plan=(
                "Choose measurements, score decisions on synthetic data, "
                "and reserve the resources for validation."
            ),
        ),
        tool(
            1,
            "submit_policy",
            policy_json=json.dumps(faster),
            hypothesis="First development candidate.",
        ),
        tool(2, "confirm", candidate_id="c1"),
        tool(
            3,
            "submit_policy",
            policy_json=json.dumps(slower),
            hypothesis="Try another plausible plan.",
        ),
        tool(4, "confirm", candidate_id="c2"),
    ]
    if not budget_exit:
        replies += [
            tool(5, "finish", candidate_id="c2", report=report),
            tool(6, "finish", candidate_id="c1", report=report),
        ]
    provider = StubProvider(replies)
    client = Fixture(root)
    closed = model.run(root, client, provider=provider, qualify=lambda *args: None)
    state = read(root / "host/search.json")
    first, second = (state["candidates"][key]["confirmation"] for key in ("c1", "c2"))
    assert {r["handle"] for r in first["samples"]} == {r["handle"] for r in second["samples"]}
    estimate = first["timing"]["families"]["candidate:0"]
    assert 0 < estimate["workload"]["savings_percent"] < 10
    assert estimate["workload"]["savings_percent"] == pytest.approx(
        0.10 * estimate["all"]["savings_percent"]
    )
    assert closed["status"] == "policy_frozen", state["receipts"]
    messages = [req for path, req in provider.requests if path == "/v1/messages"]
    assert all(
        "at any gain size" in req["system"] and "40%" not in req["system"] for req in messages
    )
    assert all(digest(reference) not in json.dumps(req) for req in messages)
    freeze = read(root / "host/freeze.json")
    assert freeze["policy"] == faster
    assert freeze["disposition"]["selected_by"] == (
        "controller_budget_fallback" if budget_exit else "agent"
    )
    payload = {"freeze": freeze, "model_closed": closed}
    if with_reference:
        payload["oracle_test"] = reference
    worker.dispatch(root, "freeze", payload=payload)
    assert client.action(dict(kind="final", handles=[], blocks=2, policies=[faster]))[
        "final_complete"
    ]
    result = read(root / "private/final-report.json")["cohorts"]["held_out"][
        "independent_discovery"
    ]
    assert result["qualified_gain_confirmed"]
    assert "joint_target_met" not in result
    if with_reference:
        assert result["agent_improves_on_reference"] is False
        assert result["timing"]["agent_vs_reference"]["ratio"] == 1


@pytest.mark.parametrize(
    ("first_call", "target_freeze", "timing_case"),
    [
        (3, False, None),
        (FIRST_SCREEN_CALL_LIMIT, False, None),
        (3, True, None),
        (3, True, "per_filter_gap"),
        (3, True, "overall_gap"),
    ],
)
def test_agent_authors_from_empty_then_compares_only_after_freeze(
    tmp_path, first_call, target_freeze, timing_case
):
    root = tmp_path / "isolated"
    task, reference = fresh(
        root, target_freeze=target_freeze, diagnostic_controls=timing_case is not None
    )
    cfg = read(root / "config.json")["comparison"]
    groups, panels = panel_groups(task["queries"], cfg)
    chosen = next(g for g in groups if all(g not in reserved for reserved in panels.values()))
    assert not list((root / "agent/policies").iterdir())
    assert (root / "agent/evidence/observations.jsonl").read_bytes() == b""
    assert ("minimum_structures" in task["limits"]) != target_freeze
    assert not any(k.startswith("bootstrap_") for k in cfg)

    class TimingFixture(SyntheticBackend):
        def execute(self, case, family, **kwargs):
            result = super().execute(case, family, **kwargs)
            if family == "empty":
                factors = {-1: 0.94, 108: 1.06}
                result["request_ns"] *= (
                    1.06 if timing_case == "overall_gap" else factors.get(case["filter"], 1)
                )
            return result

    class Fixture(LocalFixtureClient):
        def __init__(self, root):
            super().__init__(root)
            self.actions = []

        def action(self, payload):
            self.actions.append(payload)
            if timing_case is not None:
                return Engine(self.root, TimingFixture).process(uuid.uuid4().hex, payload)
            return super().action(payload)

    fixture = Fixture(root)
    first = policy("fixture-first")
    second = policy("fixture-second", ["gt", ["feature", "qualifying_count"], 1])
    selected = "c1" if target_freeze else "c2"
    responses = [
        tool(
            0,
            "plan_search",
            plan=(
                "Choose measurements, score decisions on synthetic data, "
                "and reserve the resources for validation."
            ),
        ),
        tool(1, "acquire", handles=groups[chosen], checkpoints=[4], features=["qualifying_count"]),
        tool(
            2,
            "submit_policy",
            policy_json=json.dumps(first),
            hypothesis="Test the first fixture decision.",
        ),
        tool(
            3,
            "submit_policy",
            policy_json=json.dumps(second),
            hypothesis="Test a distinct fixture decision.",
        ),
        tool(4, "confirm", candidate_id=selected),
        tool(
            5,
            "finish",
            candidate_id=selected,
            report={
                k: "This justification is synthetic development feedback." for k in REPORT_KEYS
            },
        ),
    ]
    if target_freeze:
        responses.pop(2)
    responses[2:2] = [tool(100 + i, "inspect_state") for i in range(first_call - 3)]
    provider = StubProvider(responses)
    closed = model.run(root, fixture, provider=provider, qualify=lambda *args: None)
    status = "policy_nominated" if timing_case == "overall_gap" else "policy_frozen"
    assert closed["status"] == status, read(root / "host/search.json")["receipts"]
    assert [p["kind"] for p in fixture.actions] == [
        "acquire",
        *([] if target_freeze else ["screen_quality"]),
        "screen_quality",
        "intermediate",
        "confirm",
    ]
    assert fixture.actions[0]["handles"] == groups[chosen]
    first_screened = second if target_freeze else first
    assert fixture.actions[1]["policies"] == [first_screened]
    first_screen = read(root / "host/first-screen.json")
    assert first_screen["call_number"] == first_call
    assert first_screen["policy_hashes"] == [digest(first_screened)]
    for path, req in provider.requests:
        names = {t["name"] for t in req["tools"]}
        assert "submit_policy" in names and not names & {
            "fit_policy",
            "fit_batch",
            "extend_incumbent",
            "propose_policy",
        }
        assert reference["name"] not in json.dumps(req) and digest(reference) not in json.dumps(req)
        assert ("two distinct nonempty program structures" in req["system"]) != target_freeze
    assert (
        not (root / "host/opening.json").exists()
        and not (root / "host/comparison-bootstrap.json").exists()
    )
    freeze = read(root / "host/freeze.json")
    if timing_case is not None:
        assert freeze["disposition"]["policy_sha256"] == digest(second)
        assert freeze["policy"] == second
        confirmation = read(root / "host/search.json")["candidates"][selected]["confirmation"]
        controls = confirmation["timing"]["per_filter_controls"]
        assert controls["margin"] == 0.05
        assert controls["families"]["empty"]["108"]["ratio"] == pytest.approx(1.06)
        assert not controls["families"]["empty"]["108"]["within_margin"]
    if timing_case == "overall_gap":
        with pytest.raises(ValueError, match="qualified agent nomination"):
            worker.dispatch(
                root,
                "freeze",
                payload={"freeze": freeze, "model_closed": closed, "oracle_test": reference},
            )
        assert not (root / "private/final-manifest.json").exists()
        return
    if target_freeze:
        assert freeze["disposition"]["screened_rule_structures"] == 1
        assert freeze["disposition"]["selected_by"] == "agent"
        manual = {**freeze, "disposition": {**freeze["disposition"], "selected_by": "user"}}
        with pytest.raises(ValueError, match="qualified agent nomination"):
            worker.dispatch(
                root,
                "freeze",
                payload={
                    "freeze": manual,
                    "model_closed": {**closed, "freeze_sha256": digest(manual)},
                    "oracle_test": reference,
                },
            )
    binding = {"freeze": freeze, "model_closed": closed}
    with pytest.raises(ValueError, match="reference"):
        worker.dispatch(root, "freeze", payload={**binding, "oracle_test": first})
    worker.dispatch(root, "freeze", payload={**binding, "oracle_test": reference})
    final = dict(kind="final", handles=[], blocks=2, policies=[second])
    assert fixture.action(final)["final_complete"]
    cohort = read(root / "private/final-report.json")["cohorts"]["held_out"]
    assert set(cohort["quality"]) == {"oracle_test", "candidate:0"}
    data = cohort["independent_discovery"]
    assert data["joint_target_confirmed_by_intervals"]
    assert data["timing"]["agent_vs_reference"]["ratio"] == 1
    assert data["mean_recall"]["reference"] < data["mean_recall"]["agent"]
    if timing_case == "per_filter_gap":
        assert not cohort["timing"]["per_filter_controls"]["families"]["empty"]["108"][
            "within_margin"
        ]


@pytest.mark.parametrize("discovery_guidance", [False, True])
def test_first_screen_deadline_has_no_automatic_fallback(tmp_path, discovery_guidance):
    root = tmp_path / "deadline"
    fresh(root, discovery_guidance=discovery_guidance)
    replies = [
        tool(
            0,
            "plan_search",
            plan=(
                "Choose the first measurements on synthetic data and "
                "compare decisions within the planned budget."
            ),
        )
    ]
    replies.extend(tool(i, "inspect_state") for i in range(1, FIRST_SCREEN_CALL_LIMIT - 1))
    replies.append(
        tool(
            FIRST_SCREEN_CALL_LIMIT - 1,
            "submit_policy",
            policy_json=json.dumps(empty()),
            hypothesis="placeholder",
        )
    )
    provider = StubProvider(replies)
    out = model.run(root, LocalFixtureClient(root), provider=provider, qualify=lambda *args: None)
    requests = [payload for path, payload in provider.requests if path == "/v1/messages"]
    assert all(
        (model.DISCOVERY_GUIDANCE in req["system"]) == discovery_guidance for req in requests
    )
    reminders = [
        message["content"]
        for req in requests
        for message in req["messages"]
        if isinstance(message["content"], str) and model.DISCOVERY_REMINDER in message["content"]
    ]
    assert bool(reminders) == discovery_guidance
    assert all(req["tools"] == requests[0]["tools"] for req in requests)
    assert (
        out["status"] == "first_screen_deadline_missed"
        and out["model_calls"] == FIRST_SCREEN_CALL_LIMIT
    )
    assert (
        read(root / "host/search.json")["candidates"] == {}
        and not (root / "host/first-screen.json").exists()
    )
    assert not (root / "private/query-ledger.json").exists()
    freeze = read(root / "host/freeze.json")
    worker.dispatch(root, "freeze", payload={"freeze": freeze, "model_closed": out})
    with pytest.raises(ValueError, match="requires a finalist"):
        worker.dispatch(
            root,
            "submit",
            "e" * 32,
            dict(kind="final", handles=[], blocks=2, policies=[freeze["policy"]]),
        )
