import uuid

import pytest
from fannclean import breadth
from fannclean.comparison import bootstrap, panels
from fannclean.controller import Controller
from fannclean.core import Limits, prepare, read, write
from fannclean.engine import Engine
from fannclean.model import Money
from fannproto3.compiler import compile_programs
from test_comparison import LocalFixtureClient, inputs, plan
from test_core_engine import SyntheticBackend, policy
from test_model_worker import active, authorize


def test_opening_covers_multiple_schedules_features_and_query_state():
    from fannagent.api.broad_policy import FEATURES

    points = [8, 16, 32, 64, 96, 128, 192, 256]
    records = []
    for g in range(24):
        for cp in points:
            values = {f: float(g + cp) for f in FEATURES}
            records.append(
                {
                    "run_id": "fresh",
                    "query_ordinal": len(records) + 1,
                    "group": str(g),
                    "filter": -1,
                    "features": values,
                    "observation_schedule": points,
                    "checkpoint": cp,
                    "label": {"safe": g > 8, "count_preserving": True},
                }
            )
    policies = dict(breadth.opening_policies(records, "fresh", points))
    assert len({breadth.executable(p) for p in policies.values()}) == 8
    assert len({tuple(p["programs"]["unfiltered"]["checkpoints"]) for p in policies.values()}) >= 4
    assert policies["persistent-gap"]["state_slots"] == 1
    for p in policies.values():
        code, _ = compile_programs([{"arm": 60, "policy": p, "force_continue": False}])
        assert code


def test_native_opening_and_reserved_repairs(tmp_path, monkeypatch):
    root = tmp_path / "fresh"
    prepare(
        root,
        inputs(),
        Limits(query_cap=30000, final_reserve=2000, bootstrap_draws=32),
        comparison={
            **plan("agent", 7),
            "mode": "agent_revision",
            "breadth_first": True,
            "initial_groups": 2,
            "followup_groups": 0,
            "intermediate_groups": 2,
            "repair_groups": 4,
        },
    )
    authorize(root)
    active(root)
    c = Controller(root, LocalFixtureClient(root))
    bootstrap(c, c.comparison)
    monkeypatch.setattr(
        breadth,
        "opening_policies",
        lambda *_: [
            ("early", policy(cp=2)),
            ("same-early", policy("renamed", cp=2)),
            ("safe", policy(cp=4)),
        ],
    )
    summary = breadth.opening(c)
    assert summary["distinct_executables"] == summary["distinct_stop_patterns"] == 2
    assert summary["intermediate_nominee"] == "c2"
    cid, failed = breadth.repair_parent(c)
    assert cid == "c1"
    breadth.prepare_repair(c, cid, failed)
    for i in range(2):
        path = f"policies/changed-{i}.json"
        child = policy(cp=4)
        child["programs"]["unfiltered"]["checkpoints"] += [8 + i]
        write(root / "agent" / path, child)
        result = c.call(
            uuid.uuid4().hex,
            "evaluate_revision",
            {
                "parent_candidate_id": cid,
                "policy_path": path,
                "hypothesis": "Delay the risky stops.",
            },
        )
        assert result["revision"]["original_failure_cases"] >= 14
        assert result["revision"]["previously_unmeasured_groups"] == 2
    assert not (c.repair_groups - set(c.state["measured_groups"]))
    ledger = read(root / "private/query-ledger.json")
    assert sum(r["kind"] == "revision" for r in ledger["requests"].values()) == 2
    engine = Engine(root, SyntheticBackend)
    h = panels(root, c.comparison)[0][0]
    payload = {
        "kind": "acquire",
        "handles": [h],
        "features": ["qualifying_count"],
        "checkpoints": [4],
    }
    ledger["charged"] = 27990
    write(engine.ledger.path, ledger)
    assert engine.validate_request(payload)[1] == 2
    for request in ledger["requests"].values():
        request.pop("kind")
    write(engine.ledger.path, ledger)
    with pytest.raises(ValueError, match="reserved paired-repair"):
        engine.validate_request(payload)


def test_model_tranche_limits_worst_case_before_dispatch(tmp_path):
    money = Money(tmp_path / "ledger", "fresh", "15")
    budget = money.state["cap"]
    money.reserve("a", 3000, 1000000, holdback=budget - 2500000)
    assert 0 < money.state["charged"] <= 2500000
    assert budget - money.state["charged"] >= 12500000


def test_model_starts_with_two_linked_repairs_and_returns_to_native_after_analysis(
    tmp_path, monkeypatch
):
    from fannclean import model
    from fannclean.controller import Workspace
    from test_comparison import tool
    from test_model_worker import StubProvider, response

    root = tmp_path / "episode"
    prepare(
        root,
        inputs(),
        Limits(query_cap=30000, final_reserve=2000, bootstrap_draws=32),
        comparison={
            **plan("agent", 7),
            "mode": "agent_revision",
            "breadth_first": True,
            "initial_groups": 2,
            "followup_groups": 0,
            "intermediate_groups": 2,
            "repair_groups": 4,
        },
    )
    authorize(root)
    active(root)
    client = LocalFixtureClient(root)
    monkeypatch.setattr(
        breadth, "opening_policies", lambda *_: [("early", policy(cp=2)), ("safe", policy(cp=4))]
    )

    def fixture_python(workspace, source, timeout=None):
        with monkeypatch.context() as ctx:
            ctx.chdir(workspace.root)
            exec(source, {})
        return {"exit_code": 0, "output": ""}

    monkeypatch.setattr(Workspace, "execute", fixture_python)
    answers = [
        tool(
            i,
            "propose_policy",
            base_candidate_id="c1",
            linked_repair=True,
            hypothesis="Defer the risky first stop.",
            code=f"for p in policy['programs'].values(): p['checkpoints'] = [4, {12 + i}]",
        )
        for i in range(2)
    ]
    answers.extend(tool(2 + i, "inspect_state") for i in range(6))
    answers.append(response([{"type": "text", "text": "Fixture finished."}], "end_turn"))
    provider = StubProvider(answers)
    result = model.run(root, client, provider=provider, qualify=lambda *args: None)
    assert result["status"] == "model_ended_without_finish"
    sent = [req for url, req in provider.requests if url == "/v1/messages"]
    menus = [{t["name"] for t in req["tools"]} for req in sent]
    for previous, current in zip(sent, sent[1:]):
        if (previous["system"], previous["tools"]) != (current["system"], current["tools"]):
            assert [m["role"] for m in current["messages"]] == ["user"]
            compact = current["messages"][0]["content"]
            assert "screen_board" in compact and "failure_memory" in compact
            assert "latest_proposal" in compact and "parent_checkpoint" in compact
    assert menus[:2] == [{"propose_policy"}] * 2
    assert "research_python" in menus[2] and "research_python" not in menus[8]
    assert {"propose_policy", "confirm", "finish"} <= menus[8]
    state = read(root / "host/search.json")
    assert len(state["revisions"]) == 2 and len(state["opening"]["screened"]) == 2
    assert all(r["previously_unmeasured_groups"] == 2 for r in state["revisions"])


def test_interrupted_breadth_episode_cannot_spend_held_out_reserve(tmp_path, monkeypatch):
    import sys

    from fannclean import __main__ as cli

    root = tmp_path / "interrupted"
    prepare(
        root,
        inputs(),
        Limits(query_cap=30_000, final_reserve=2000),
        comparison={
            **plan("agent", 7),
            "mode": "agent_revision",
            "breadth_first": True,
            "initial_groups": 2,
            "followup_groups": 0,
        },
    )
    authorize(root)
    write(root / "host/model-closed.json", {"model_closed": True})
    write(root / "host/freeze.json", {"disposition": {"status": "incomplete"}})
    monkeypatch.setattr(
        sys, "argv", ["fannclean", "finalize", "--root", str(root), "--worker-root", str(root)]
    )
    with pytest.raises(ValueError, match="held-out reservation"):
        cli.main()
    assert not (root / "host/finalization-started.json").exists()


def test_failure_memory_and_native_stop_changes(tmp_path):
    from types import SimpleNamespace

    from fannclean.revision import record_stop_changes

    def row(h, cp, recall=0.8, **fields):
        return (
            dict(
                handle=h,
                filter=32,
                checkpoint=cp,
                recall=recall,
                native_recall=1,
                count=10,
                native_count=10,
                fault=False,
                exhausted=False,
                request_id="prior",
                family="candidate:0",
            )
            | fields
        )

    def measured(name, rows, cp=2):
        return {
            "policy": policy(name, cp=cp),
            "hash": name,
            "screen_family": "candidate:0",
            "screen_result": {"request_id": name, "quality": rows},
        }

    original = [row(h, 32) for h in ["same", "later", "native", "earlier", "missing", "fault"]]
    changed = [
        row("same", 32),
        row("later", 96),
        row("native", 0, 1),
        row("earlier", 16, 1),
        row("fault", 0, exhausted=True),
    ]
    c = SimpleNamespace(
        root=tmp_path,
        run_id="run",
        state={
            "candidates": {
                "c1": measured("parent", original),
                "c2": measured("renamed", original),
                "c3": measured("child", changed, 4),
            },
            "revisions": [],
        },
    )
    delta = record_stop_changes(c, "c1", "c3", paired=False)
    cases = {r["handle"]: r for r in read(tmp_path / "agent" / delta["artifact"])["cases"]}
    assert {k: r["decision"] for k, r in cases.items()} == {
        "earlier": "earlier_stop",
        "later": "later_stop",
        "same": "unchanged",
        "native": "continued_to_native",
        "missing": "unmeasured",
        "fault": "indeterminate",
    }
    assert cases["later"]["child_losses"] == ["recall"] and cases["native"]["child_losses"] == []
    assert cases["missing"]["child_losses"] is None and cases["native"]["child_checkpoint"] == 0
    memory = breadth.failure_memory(c)
    assert memory["latest_proposal"] == delta
    assert [(v["handle"], v["distinct_policies"]) for v in memory["recurring_stops"]] == [
        ("same", 2)
    ]
    # Reload from the same JSON state used to start the next model context.
    write(tmp_path / "state.json", c.state)
    c.state = read(tmp_path / "state.json")
    assert breadth.failure_memory(c) == memory
