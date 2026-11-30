"""Breadth-first opening and paired repair opportunities within one clean episode."""

import json
import uuid

from fannagent.api.broad_policy import validate

from .comparison import dispatch, panels
from .core import digest, write
from .revision import (
    bad_stop,
    candidate_measurements,
    quality_losses,
    record_stop_changes,
    repair_cases,
)


def executable(policy):
    return digest({k: policy[k] for k in ("programs", "fuel", "state_slots")})


def opening_policies(records, run_id, schedule, max_loss=None):
    from .fit import fit

    gap = ["frontier_gap"]
    count = ["qualifying_count", "retained_count"]
    distance = ["frontier_distance", "tenth_distance", "first_distance"]
    motion = ["top10_new_since_previous", "previous_tenth_distance", "qualifying_count"]
    settings = [
        ("gap", "threshold", gap, schedule, 1),
        ("counts", "threshold", count, schedule[1::2], 1),
        ("distance", "threshold", distance, schedule[2::2], 1),
        ("work", "threshold", ["layer0_distance_evaluations"], schedule[3:], 1),
        ("tree", "tree", gap + count + distance, schedule, 3),
        ("late-linear", "linear", gap + count + distance, schedule[4:], 1),
        ("turnover-tree", "tree", motion, schedule, 2),
    ]
    for name, method, features, points, depth in settings:
        policy = fit(
            records,
            run_id=run_id,
            method=method,
            features=features,
            checkpoints=points,
            depth=depth,
            max_loss=max_loss,
        )["policy"]
        yield name, policy
        if name == "gap":
            # A stop requires the learned signal on two consecutive scheduled frames.
            stateful = {**policy, "state_slots": 1, "programs": {}}
            for condition, program in policy["programs"].items():
                signal = program["root"]
                stateful["programs"][condition] = {
                    **program,
                    "root": ["and", ["gt", ["state", 0], 0], signal],
                    "updates": {"0": ["if", signal, 1, 0]},
                }
            yield "persistent-gap", validate(stateful)


def opening(controller):
    with (controller.root / "agent/evidence/observations.jsonl").open() as stream:
        records = [json.loads(line) for line in stream]
    design = controller.comparison
    paths, seen = [], set()
    for name, policy in opening_policies(
        records, controller.run_id, design["bootstrap_checkpoints"], controller.max_loss
    ):
        key = executable(policy)
        if key in seen:
            continue
        seen.add(key)
        path = f"policies/opening-{name}.json"
        write(controller.root / "agent" / path, {**policy, "name": name})
        paths.append(path)
    for offset in range(0, len(paths), 4):
        dispatch(controller, "screen_quality", policy_paths=paths[offset : offset + 4])
    board = scoreboard(controller)
    eligible = [r for r in board if r["early_stops"] and r["quality_pass"]]
    promoted = max(eligible, key=lambda r: r["coverage_pct"]) if eligible else None
    if promoted:
        dispatch(controller, "confirm_intermediate", candidate_id=promoted["id"])
    return {
        "screened": board,
        "distinct_executables": len(seen),
        "distinct_stop_patterns": len({r["stop_pattern"] for r in board}),
        "intermediate_nominee": promoted["id"] if promoted else None,
    }


def scoreboard(controller):
    board = []
    for cid, candidate in controller.state["candidates"].items():
        result, family = candidate["screen_result"], candidate["screen_family"]
        rows = [
            r
            for r in result["quality"]
            if r["family"] == family and r.get("panel") != "original_failures"
        ]
        if not rows:
            continue
        panel = rows[0].get("panel", "development")
        summary = result["first_stop"][panel][family]["all"]
        pattern = sorted((r["handle"], r["checkpoint"]) for r in rows)
        board.append(
            {
                "id": cid,
                "policy": candidate["policy"]["name"],
                "panel": panel,
                "safe_stops": summary["safe_stops"],
                "early_stops": summary["early_stops"],
                "quality_pass": summary["quality_pass"],
                "relative_mean_recall_loss": summary["relative_mean_recall_loss"],
                "cases": len(rows),
                "coverage_pct": summary["stop_native_reference_pct"] or 0,
                "failures": sum(bad_stop(r) or bool(r["fault"] or r["exhausted"]) for r in rows),
                "stop_pattern": digest(pattern)[:16],
            }
        )
    return board


def failure_memory(controller):
    """Count distinct executables per observed failing first stop across development panels."""
    from collections import defaultdict

    failures = defaultdict(set)
    latest = {}
    last_proposal = None
    for cid, candidate in sorted(
        controller.state["candidates"].items(), key=lambda x: int(x[0][1:])
    ):
        identity = executable(candidate["policy"])
        for result, family in candidate_measurements(controller.state, cid):
            for row in result["quality"]:
                if row["family"] != family:
                    continue
                latest[row["handle"]] = (cid, row)
                if bad_stop(row):
                    failures[row["handle"], row["filter"], row["checkpoint"]].add(identity)
        if candidate.get("stop_changes"):
            last_proposal = candidate["stop_changes"]
    recurring = []
    for (handle, condition, cp), identities in failures.items():
        if len(identities) < 2:
            continue
        cid, row = latest[handle]
        recurring.append(
            {
                "handle": handle,
                "filter": condition,
                "failed_checkpoint": cp,
                "distinct_policies": len(identities),
                "latest_tested_candidate": cid,
                "latest_checkpoint": row["checkpoint"],
                "latest_losses": quality_losses(row),
            }
        )
    recurring.sort(
        key=lambda r: (
            not (r["latest_losses"] and r["failed_checkpoint"] == r["latest_checkpoint"]),
            -r["distinct_policies"],
            r["handle"],
            r["failed_checkpoint"],
        )
    )
    path = "evidence/recurring-stops.json"
    write(controller.root / "agent" / path, {"run_id": controller.run_id, "cases": recurring})
    return {
        "recurring_cases": len(recurring),
        "recurring_stops": recurring[:10],
        "full_recurring_stops": path,
        "latest_proposal": last_proposal,
    }


def repair_parent(controller):
    # Prefer a different original hypothesis on the second reserved round.
    tested = {r["parent_candidate_id"] for r in controller.state["revisions"]}
    choices = []
    for cid, candidate in controller.state["candidates"].items():
        for result, family in candidate_measurements(controller.state, cid):
            rows = repair_cases(result, family, controller.max_loss)
            failures = [r for r in rows if bad_stop(r) and r["checkpoint"] < 4096]
            safe = [
                r
                for r in rows
                if r["checkpoint"] > 0 and not bad_stop(r) and not r["fault"] and not r["exhausted"]
            ]
            if failures:
                coverage = sum(r["native_reference_ns"] for r in safe) / max(
                    1, sum(r["native_reference_ns"] for r in rows)
                )
                rank = (
                    cid not in tested,
                    bool(safe),
                    coverage / (1 + len(failures) / len(rows)),
                    len(rows),
                    cid,
                )
                choices.append((rank, cid, failures[0]))
    if choices:
        _, cid, failed = max(choices, key=lambda choice: choice[0])
        return cid, failed


def prepare_repair(controller, parent_id, failed):
    if any(r["candidate_id"] == parent_id for r in controller.state["investigations"]):
        return
    cp = failed["checkpoint"]
    later = sorted({min(4096, cp + step) for step in (16, 32, 64)})
    dispatch(
        controller,
        "investigate_stop",
        candidate_id=parent_id,
        handle=failed["handle"],
        later_checkpoints=later,
        features=["qualifying_count", "frontier_gap", "tenth_distance"],
    )


def propose(controller, args, resources):
    parent_id = args["base_candidate_id"]
    parent = controller.state["candidates"][parent_id]
    path = f"policies/proposal-{uuid.uuid4().hex}.json"
    # Source runs only inside the existing networkless research workspace.
    source = (
        "import json\nfrom pathlib import Path\npolicy = "
        + repr(parent["policy"])
        + "\n"
        + args["code"]
        + "\nPath("
        + repr(path)
        + ").write_text(json.dumps(policy, allow_nan=False))\n"
    )
    receipt = controller.workspace.execute(source, resources["discovery_seconds_remaining"] - 60)
    if receipt["exit_code"] != 0:
        raise ValueError("Policy authoring failed: " + receipt["output"][-2500:])
    key = executable(controller.workspace.policy(path))
    if any(executable(c["policy"]) == key for c in controller.state["candidates"].values()):
        raise ValueError(
            "That executable was already tested. Change the stopping decisions or schedule."
        )
    if args["linked_repair"]:
        return controller._call(
            "evaluate_revision",
            {
                "parent_candidate_id": parent_id,
                "policy_path": path,
                "hypothesis": args["hypothesis"],
            },
        )
    _, _, handles = panels(controller.root, controller.comparison)
    feedback = controller.screen([path], handles, None)
    child_id = feedback["candidate_ids"][0]
    feedback["stop_changes"] = record_stop_changes(controller, parent_id, child_id, paired=False)
    return feedback


def repair_brief(controller, cid):
    from collections import Counter

    rows = {}
    for result, family in candidate_measurements(controller.state, cid):
        for row in result["quality"]:
            if row["family"] == family:
                rows[row["handle"]] = row
    failures = Counter((r["filter"], r["checkpoint"]) for r in rows.values() if bad_stop(r))
    good = Counter(
        (r["filter"], r["checkpoint"])
        for r in rows.values()
        if r["checkpoint"] > 0 and not bad_stop(r) and not r["fault"] and not r["exhausted"]
    )
    return [
        {"filter": t, "checkpoint": cp, "failed": n, "safe_at_same_point": good[t, cp]}
        for (t, cp), n in failures.most_common()
    ]


def guard_failed_cells(controller, cid):
    # Guaranteed paired experiment if model authoring repeatedly fails or uses its tranche.
    policy = dict(controller.state["candidates"][cid]["policy"])
    policy["programs"] = {k: dict(p) for k, p in policy["programs"].items()}
    by_condition = {}
    for cell in repair_brief(controller, cid):
        t = cell["filter"]
        by_condition.setdefault("unfiltered" if t < 0 else f"votes{t}", []).append(
            cell["checkpoint"]
        )
    for condition, points in by_condition.items():
        program = policy["programs"][condition]
        # Balanced Boolean tree keeps a long list of failed points within VM depth.
        guards = [["eq", ["feature", "checkpoint"], cp] for cp in sorted(set(points))]
        while len(guards) > 1:
            guards = [
                ["or", *guards[i : i + 2]] if i + 1 < len(guards) else guards[i]
                for i in range(0, len(guards), 2)
            ]
        program["root"] = ["and", ["not", guards[0]], program["root"]]
    path = f"policies/guard-{uuid.uuid4().hex}.json"
    write(controller.root / "agent" / path, validate(policy))
    return dispatch(
        controller,
        "evaluate_revision",
        parent_candidate_id=cid,
        policy_path=path,
        hypothesis="Continue in the filter and checkpoint cells with measured failed stops.",
    )


def progress(controller):
    candidates = controller.state["candidates"].values()
    return (
        len({executable(c["policy"]) for c in candidates}),
        sum("intermediate" in c for c in candidates),
        sum("confirmation" in c for c in candidates),
    )
