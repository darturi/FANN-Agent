import sys
import uuid
from types import SimpleNamespace

import pytest
from fannclean.comparison import bootstrap, panels
from fannclean.controller import REPORT_KEYS, Controller
from fannclean.core import Limits, prepare, read, verify_initial, write
from fannclean.deploy import package, verify_package, verify_runtime_assets
from fannclean.engine import Engine
from test_comparison import LocalFixtureClient, finalize, inputs, plan
from test_core_engine import SyntheticBackend, policy
from test_model_worker import active, authorize
from test_search_deploy import minimal_engine


def call(controller, name, **args):
    return controller.call(uuid.uuid4().hex, name, args)


@pytest.mark.parametrize("failure_panel", ["intermediate", "ordinary", "first_repair"])
def test_confirmation_preserves_unseen_groups_for_repair(tmp_path, failure_panel):
    root = tmp_path / "panels"
    prepare(
        root,
        inputs(),
        Limits(query_cap=30_000, final_reserve=2000, bootstrap_draws=32),
        comparison={
            **plan("agent", 7),
            "mode": "agent_revision",
            "initial_groups": 2,
            "followup_groups": 0,
            "intermediate_groups": 2,
            "repair_groups": 4,
        },
    )
    authorize(root)
    active(root)

    class Backend(SyntheticBackend):
        def execute(self, case, family, **kwargs):
            result = super().execute(case, family, **kwargs)
            if result["checkpoint"] == 2 and case["group"] != failed:
                result["output"] = self.native
            return result

    class Client(LocalFixtureClient):
        def action(self, payload):
            return Engine(self.root, Backend).process(uuid.uuid4().hex, payload)

    client = Client(root)
    c = Controller(root, client)
    initial, _, screening = panels(root, c.comparison)
    ordinary = (
        {r["group"] for r in c.development.values()} - c.intermediate_groups - c.repair_groups
    )
    ordinary -= {c.development[h]["group"] for h in initial + screening}
    failed = min(
        {
            "intermediate": c.intermediate_groups,
            "ordinary": ordinary,
            "first_repair": c.repair_groups,
        }[failure_panel]
    )
    bootstrap(c, c.comparison)
    write(root / "agent/policies/early.json", policy("early", cp=2))
    write(root / "agent/policies/later.json", policy("later", cp=4))
    assert "error" not in call(c, "screen_quality", policy_paths=["policies/early.json"])
    for groups in (c.intermediate_groups, c.repair_groups):
        reserved = next(h for h, r in c.development.items() if r["group"] in groups)
        assert (
            "reserved"
            in call(
                c, "acquire", handles=[reserved], checkpoints=[2], features=["qualifying_count"]
            )["error"]
        )
    intermediate = call(c, "confirm_intermediate", candidate_id="c1")
    assert intermediate["quality_cases"] == 14 and intermediate["timing"] is None
    assert intermediate["fresh_repair_reserve_groups"] == 4
    before = client.status()["queries_charged"]
    result = call(c, "confirm", candidate_id="c1")
    assert result["quality_failure_cases"] == 7 and not result["full_quality"]
    if failure_panel == "intermediate":
        assert client.status()["queries_charged"] == before
    else:
        assert result["stage"] == "confirmation_stopped_for_repairs"
    assert result["fresh_repair_reserve_groups"] == (3 if failure_panel == "first_repair" else 4)
    failures = {h for h, r in c.development.items() if r["group"] == failed}
    call(
        c,
        "investigate_stop",
        candidate_id="c1",
        handle=min(failures),
        later_checkpoints=[4],
        features=["qualifying_count"],
    )
    seen = set(c.state["measured_groups"])
    revision = call(
        c,
        "evaluate_revision",
        parent_candidate_id="c1",
        policy_path="policies/later.json",
        hypothesis="Delay the first stop until checkpoint four.",
    )
    child = c.state["candidates"][revision["revision"]["revised_candidate_id"]]
    quality = child["screen_result"]["quality"]
    assert {r["handle"] for r in quality if r["panel"] == "original_failures"} == failures
    assert {r["group"] for r in quality if r["panel"] == "fresh"} <= c.repair_groups - seen
    assert revision["revision"]["paired_quality_changes"]["original_failures"]["fixed"] == 7
    passed = call(c, "confirm", candidate_id=revision["revision"]["revised_candidate_id"])
    assert (
        passed["full_quality"]
        and passed["quality_cases"] == 84
        and passed["timing"]["controls_pass"]
    )


def test_final_driver_uses_admitted_manifest_with_global_freeze_unavailable(tmp_path, monkeypatch):
    from fannclean import driver, worker
    from fannclean.core import digest
    from fannclean.deploy import ContainerExecutor, software_tree

    root = tmp_path / "held-out"
    prepare(root, inputs(), Limits(bootstrap_draws=32), comparison=plan("agent", 7))
    software_tree(minimal_engine(tmp_path), root / "private/engine")
    authorize(root)
    active(root)
    run_id = read(root / "config.json")["run_id"]
    freeze = {
        "run_id": run_id,
        "policy": policy(),
        "test_feedback_seen": False,
        "disposition": {"status": "policy_frozen"},
    }
    closed = {"run_id": run_id, "model_closed": True, "freeze_sha256": digest(freeze)}
    worker.dispatch(root, "freeze", payload={"freeze": freeze, "model_closed": closed})
    action = {"kind": "final", "handles": [], "policies": [freeze["policy"]], "blocks": 2}
    identity = uuid.uuid4().hex
    worker.dispatch(root, "submit", identity, action)
    request = read(root / "private/queue" / identity / "request.json")
    assert digest(request["final_manifest"]) == request["manifest_sha256"]
    (root / "private/final-manifest.json").rename(tmp_path / "login-node-only.json")
    monkeypatch.setattr("fannclean.deploy.verify_runtime_assets", lambda _: None)
    write(root / "deployment.json", {"snapshot": "/unused", "image": "/unused"})
    directory = root / "private/builds" / identity

    def invoke(phase):
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "driver",
                phase,
                "--root",
                str(root),
                "--directory",
                str(directory),
                "--identity",
                identity,
            ],
        )
        driver.main()

    def run(cmd, **kwargs):
        if cmd[0] == "make":
            (kwargs["cwd"] / "vector.so").write_bytes(b"synthetic")
            return SimpleNamespace(stdout=b"", stderr=b"", returncode=0)
        invoke("compile")

    def popen(*args, **kwargs):
        invoke("execute")
        return SimpleNamespace(wait=lambda **kwargs: 0)

    monkeypatch.setattr("subprocess.run", run)
    monkeypatch.setattr("subprocess.Popen", popen)
    monkeypatch.setattr(
        driver, "Postgres", lambda _, bindings, path: SyntheticBackend(bindings, path)
    )
    bad = {**request["final_manifest"], "freeze": {**freeze, "policy": policy("changed")}}
    with pytest.raises(ValueError, match="frozen"):
        Engine(root, SyntheticBackend).process(identity, action, bad)
    assert not (root / "private/final-started.json").exists()
    result = ContainerExecutor(root)(identity, action, 600, request["final_manifest"])
    assert result["final_complete"]
    report = read(root / "private/final-report.json")
    assert report["agent_freeze_sha256"] == digest(freeze)
    assert report["cohorts"]["held_out"]["cases"] == 28


def test_revision_uses_failed_stop_as_evidence_and_rechecks_other_groups(tmp_path):
    root = tmp_path / "revision"
    limits = Limits(query_cap=20_000, final_reserve=2000, bootstrap_draws=60)
    prepare(
        root,
        inputs(),
        limits,
        comparison={
            **plan("agent", 7),
            "mode": "agent_revision",
            "initial_groups": 4,
            "followup_groups": 0,
            "intermediate_groups": 2,
            "repair_groups": 4,
        },
    )
    authorize(root)
    active(root)
    design = read(root / "config.json")["comparison"]
    _, _, screening = panels(root, design)
    bad_group = screening[0].rsplit("-", 1)[0]

    class PartialFailure(SyntheticBackend):
        def execute(self, case, family, **kwargs):
            result = super().execute(case, family, **kwargs)
            if result["checkpoint"] == 2 and case["group"] != bad_group:
                result["output"] = self.native
            return result

    class Client(LocalFixtureClient):
        def action(self, payload):
            return Engine(self.root, PartialFailure).process(uuid.uuid4().hex, payload)

    client = Client(root)
    controller = Controller(root, client)
    start = bootstrap(controller, design)
    write(root / "agent/policies/early.json", policy("early", cp=2))
    write(
        root / "agent/policies/alternative.json",
        policy("alternative", ["gt", ["feature", "qualifying_count"], 1], cp=4),
    )
    write(root / "agent/policies/later.json", policy("later", cp=4))
    first = call(controller, "screen_quality", policy_paths=["policies/early.json"])
    assert first["timing"] is None
    assert not first["full_quality"]
    coverage = first["first_stop_by_panel"]["development"]["candidate:0"]
    assert coverage["early_stops"] == 14 and coverage["safe_stops"] == 7
    assert coverage["safe_stop_native_reference_pct"] == 50
    assert "paired" not in coverage
    assert call(controller, "inspect_state")["recent_candidates"][0]["savings_percent"] is None
    assert first["quality_failure_cases"] == 7
    call(controller, "evaluate", policy_paths=["policies/alternative.json"])
    report = {
        field: "Explanation grounded in measured development evidence." for field in REPORT_KEYS
    }
    assert (
        "investigate_stop" in call(controller, "finish", candidate_id=None, report=report)["error"]
    )
    revision_args = {
        "parent_candidate_id": "c1",
        "policy_path": "policies/later.json",
        "hypothesis": "Wait to checkpoint 4 because later prefixes restored recall.",
    }
    assert "investigate" in call(controller, "evaluate_revision", **revision_args)["error"]
    private_handle = next(
        c["handle"] for c in read(root / "private/cases.json") if c["role"] == "test"
    )
    arguments = {"candidate_id": "c1", "later_checkpoints": [4], "features": ["qualifying_count"]}
    assert (
        "measured failed stop"
        in call(controller, "investigate_stop", handle=private_handle, **arguments)["error"]
    )
    failed_handle = first["counterexamples"][0]["handle"]
    evidence = call(controller, "investigate_stop", handle=failed_handle, **arguments)
    assert evidence["later_prefixes_measured"] == 1
    assert [r["recall"] for r in evidence["prefix_scores"] if r["handle"] == failed_handle] == [
        0,
        1,
    ]
    assert len(read(root / "agent" / evidence["artifact"])["successful_peers"]) == 1

    unchanged = {**revision_args, "policy_path": "policies/early.json"}
    assert "change the executable" in call(controller, "evaluate_revision", **unchanged)["error"]
    seen_before = set(controller.state["measured_groups"])
    response = call(controller, "evaluate_revision", **revision_args)
    assert response["timing"] is None
    revised = response["revision"]
    assert revised["original_failure_cases"] == 7
    assert revised["paired_quality_changes"]["original_failures"]["fixed"] == 7
    assert revised["paired_quality_changes"]["fresh"]["retained_safe_stops"] == 14
    assert response["first_stop_by_panel"]["original_failures"]["candidate:1"]["safe_stops"] == 7
    assert response["first_stop_by_panel"]["fresh"]["candidate:1"]["safe_stops"] == 14
    rows = controller.state["candidates"][revised["revised_candidate_id"]]["screen_result"][
        "quality"
    ]
    original = {r["handle"] for r in rows if r["panel"] == "original_failures"}
    assert original == {r["handle"] for r in first["counterexamples"]}
    assert {r["group"] for r in rows if r["panel"] == "fresh"}.isdisjoint(seen_before)
    assert read(root / "agent/evidence" / revised["request_id"] / "revision.json") == revised
    assert revised["previously_unmeasured_groups"] == 2
    assert revised["investigation_request_ids"] == [evidence["request_id"]]
    revised_id = revised["revised_candidate_id"]
    assert (
        "confirmation"
        in call(controller, "finish", candidate_id=revised_id, report=report)["error"]
    )
    # Changing a passing child back to the early stop should reopen all original
    # failures, even though parent and child both pass every new vector.
    regression_args = {
        **revision_args,
        "parent_candidate_id": revised_id,
        "policy_path": "policies/early.json",
    }
    seen_before = set(controller.state["measured_groups"])
    regression = call(controller, "evaluate_revision", **regression_args, blocks=2)
    panels_by_family = regression["first_stop_by_panel"]
    assert "paired" not in panels_by_family["original_failures"]["candidate:1"]
    assert panels_by_family["fresh"]["candidate:1"]["paired"]["samples"] == 28
    changes = regression["revision"]["paired_quality_changes"]
    assert changes["original_failures"]["new_failures"] == 7
    assert changes["fresh"]["new_failures"] == 0
    assert panels_by_family["fresh"]["candidate:1"]["example_failure_handles"] == []
    assert (
        set(panels_by_family["original_failures"]["candidate:1"]["example_failure_handles"])
        <= original
    )
    child = controller.state["candidates"][regression["revision"]["revised_candidate_id"]]
    fresh_rows = [r for r in child["screen_result"]["quality"] if r["panel"] == "fresh"]
    assert {r["group"] for r in fresh_rows}.isdisjoint(seen_before)
    assert {r["handle"] for r in child["screen_result"]["samples"]} == {
        r["handle"] for r in fresh_rows
    }
    charged = client.status()["queries_charged"]
    assert (
        "no fresh development" in call(controller, "evaluate_revision", **regression_args)["error"]
    )
    assert client.status()["queries_charged"] == charged
    assert call(controller, "confirm", candidate_id=revised_id)["full_quality"]
    outcome = call(controller, "finish", candidate_id=revised_id, report=report)
    assert outcome["status"] == "policy_frozen"
    assert outcome["targeted_investigations"] == 1 and outcome["evaluated_revisions"] == 2
    from fannclean.core import digest

    held_out = finalize(
        root,
        client,
        {
            **start,
            "run_id": controller.run_id,
            "model_closed": True,
            "model_charged_usd": "0",
            "freeze_sha256": digest(read(root / "host/freeze.json")),
        },
    )
    assert held_out["cohorts"]["held_out"]["qualified_agent_win"]
    assert set(held_out["cohorts"]) == {"held_out"}
    final_quality = held_out["cohorts"]["held_out"]["quality"]["candidate:0"]
    assert final_quality["safe_stop_cases"] == 28
    assert final_quality["paired_native_time"]["safe_stop_native_pct"] == 100


def test_archive_preparation_imports_only_static_pins(tmp_path):
    source = minimal_engine(tmp_path)
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    (snapshot / "PG_VERSION").write_text("17")
    image = tmp_path / "image.sif"
    image.write_bytes(b"synthetic image")
    previous = tmp_path / "previous"
    package(previous, inputs(), source, snapshot, image, "sha256:" + "a" * 64)
    (previous / "agent/evidence/observations.jsonl").write_text("old observation")
    write(previous / "host/history.json", {"prior": "old conversation"})
    write(previous / "agent/policies/old.json", policy())
    fresh = tmp_path / "fresh"
    package(fresh, inputs(), None, None, None, None, asset_stage=previous)
    verify_package(fresh)
    verify_initial(fresh)
    verify_runtime_assets(fresh)
    assert read(fresh / "config.json")["run_id"] != read(previous / "config.json")["run_id"]
    assert not any((fresh / "agent/policies").iterdir())
    assert not (fresh / "host").exists()
    assert not (fresh / "agent/evidence/observations.jsonl").read_bytes()
    (snapshot / "extra").write_text("unexpected database file")
    with pytest.raises(ValueError, match="static snapshot changed"):
        verify_runtime_assets(fresh)
    write(previous / "deployment.json", {"invalid": True})
    with pytest.raises(ValueError, match="recorded static asset differs"):
        package(tmp_path / "rejected", inputs(), None, None, None, None, asset_stage=previous)
