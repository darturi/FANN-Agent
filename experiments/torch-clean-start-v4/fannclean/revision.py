"""Investigate a measured bad stop and screen a revised policy on other queries."""

from collections import defaultdict

from fannagent.api.broad_policy import condition_name

from .comparison import check_portfolio
from .core import digest, write
from .feedback import intact, panel_quality, preserves_quality


def bad_stop(row):
    return (
        row["checkpoint"] > 0
        and not row["fault"]
        and not row["exhausted"]
        and (row["recall"] + 1e-12 < row["native_recall"] or row["count"] < row["native_count"])
    )


def candidate_measurements(state, candidate_id):
    policy_hash = state["candidates"][candidate_id]["hash"]
    same_policy = {key for key, c in state["candidates"].items() if c["hash"] == policy_hash}
    for key, candidate in state["candidates"].items():
        if key in same_policy:
            yield candidate["screen_result"], candidate["screen_family"]
            if candidate.get("intermediate"):
                yield candidate["intermediate"], "candidate:0"
            if candidate.get("confirmation"):
                yield candidate["confirmation"], "candidate:0"
    for revision in state["revisions"]:
        if revision["parent_candidate_id"] in same_policy:
            child = state["candidates"][revision["revised_candidate_id"]]
            yield child["screen_result"], revision["parent_family"]


def investigate(controller, args):
    candidate_id, handle = args["candidate_id"], args["handle"]
    candidate = controller.state["candidates"][candidate_id]
    points, features = args["later_checkpoints"], args["features"]
    check_portfolio(points, features)
    failing = None
    for measurement, family in candidate_measurements(controller.state, candidate_id):
        rows = [row for row in measurement["quality"] if row["family"] == family]
        failing = next((row for row in rows if row["handle"] == handle and bad_stop(row)), None)
        if failing:
            break
    if failing is None:
        raise ValueError(
            "choose a development handle with a measured failed stop for this candidate"
        )
    point = failing["checkpoint"]
    if points[0] <= point:
        raise ValueError("every later checkpoint must follow the measured failed stop")
    peers = sorted(
        (
            row
            for row in rows
            if row["filter"] == failing["filter"]
            and row["group"] != failing["group"]
            and row["checkpoint"] > 0
            and not row["fault"]
            and not row["exhausted"]
            and not bad_stop(row)
        ),
        key=lambda row: (abs(row["checkpoint"] - point), row["handle"]),
    )[:2]
    selected = [failing, *peers]
    predicate = condition_name(failing["filter"])
    schedule = candidate["policy"]["programs"][predicate]["checkpoints"]
    # Previous-frame features at the failure depend on the declared prefix schedule.
    checkpoints = [cp for cp in schedule if cp <= point] + points
    result = controller.remote(
        {
            "kind": "acquire",
            "handles": [row["handle"] for row in selected],
            "checkpoints": checkpoints,
            "features": features,
        }
    )
    relative = f"evidence/{result['request_id']}/stop-investigation.json"
    audit = {
        "candidate_id": candidate_id,
        "failed_stop": failing,
        "successful_peers": peers,
        "requested_checkpoints": checkpoints,
        "observations": result["evidence"],
    }
    write(controller.root / "agent" / relative, audit)
    receipt = {
        "candidate_id": candidate_id,
        "handle": handle,
        "groups": [row["group"] for row in selected],
        "source_request_id": failing["request_id"],
        "request_id": result["request_id"],
        "later_prefixes_measured": sum(
            row["handle"] == handle and row["checkpoint"] > point for row in result["evidence"]
        ),
        "artifact": relative,
    }
    if any(row["handle"] == handle and row["checkpoint"] == point for row in result["evidence"]):
        controller.state["investigations"].append(receipt)
    return {
        **receipt,
        "prefix_scores": [
            {
                "handle": row["handle"],
                "checkpoint": row["checkpoint"],
                "recall": row["label"]["recall"],
                "native_recall": row["native_recall"],
                "count": row["label"]["result_count"],
                "native_count": row["native_count"],
            }
            for row in result["evidence"]
        ],
    }


def revision_panel(controller, parent_id):
    investigations = [
        row for row in controller.state["investigations"] if row["candidate_id"] == parent_id
    ]
    parent = controller.state["candidates"][parent_id]
    # Keep ancestral regression cases even when an intermediate revision fixed them.
    original = {
        row["handle"]
        for row in parent["screen_result"]["quality"]
        if row.get("panel") == "original_failures"
    }
    inherited = bool(original)
    investigatable = False
    for result, family in candidate_measurements(controller.state, parent_id):
        for row in result["quality"]:
            if row["family"] == family and not preserves_quality(row):
                original.add(row["handle"])
                investigatable |= bad_stop(row)
    if not original:
        raise ValueError("revision requires a measured failure or an inherited regression case")
    if investigatable and not (investigations or inherited):
        raise ValueError("investigate a measured failed stop from the parent first")
    seen = set(controller.state["measured_groups"])
    eligible = defaultdict(list)
    for item in controller.development.values():
        if item["group"] not in seen and item["group"] not in controller.intermediate_groups:
            eligible[item["group"]].append(item["handle"])
    seed = controller.comparison["seed"]
    chosen = sorted(
        eligible, key=lambda group: (group not in controller.repair_groups, digest([seed, group]))
    )[: controller.comparison["screen_groups"]]
    if not chosen:
        raise ValueError("no fresh development vectors remain for a revision")
    return (
        sorted(original),
        [handle for group in chosen for handle in sorted(eligible[group])],
        [row["request_id"] for row in investigations],
    )


def revision_outcomes(rows):
    """Count paired quality changes on identical handles, separately for repair and transfer."""
    by_case = defaultdict(dict)
    for row in rows:
        by_case[row["panel"], row["handle"]][row["family"]] = row
    outcomes = {}
    for (panel, _), pair in by_case.items():
        parent, child = pair["candidate:0"], pair["candidate:1"]
        before, after = preserves_quality(parent), preserves_quality(child)
        counts = outcomes.setdefault(
            panel,
            {
                "cases": 0,
                "fixed": 0,
                "still_failing": 0,
                "new_failures": 0,
                "both_pass": 0,
                "parent_safe_stops": 0,
                "retained_safe_stops": 0,
            },
        )
        counts["cases"] += 1
        if before:
            change = "both_pass" if after else "new_failures"
        else:
            change = "fixed" if after else "still_failing"
        counts[change] += 1
        if before and parent["checkpoint"] > 0:
            counts["parent_safe_stops"] += 1
            counts["retained_safe_stops"] += int(after and child["checkpoint"] > 0)
    return outcomes


def quality_losses(row):
    return [
        name
        for name, lost in (
            ("recall", row["recall"] + 1e-12 < row["native_recall"]),
            ("count", row["count"] < row["native_count"]),
            ("fault", row.get("fault")),
            ("fuel", row.get("exhausted")),
        )
        if lost
    ]


def compare_failed_stops(state, parent_id, child_id, paired):
    """Compare native first stops on identical handles, retaining unmeasured cases."""
    child = state["candidates"][child_id]
    result = child["screen_result"]
    previous = {}
    for measured, family in candidate_measurements(state, parent_id):
        for row in measured["quality"]:
            if row["family"] == family and not preserves_quality(row):
                previous[row["handle"]] = row
    child_rows = {
        r["handle"]: r for r in result["quality"] if r["family"] == child["screen_family"]
    }
    if paired:
        # The paired parent arm is the reference for this comparison. Include inherited
        # regression cases even if the parent already repaired them on an earlier round.
        for row in result["quality"]:
            if row["family"] == "candidate:0" and (
                row["panel"] == "original_failures"
                or not preserves_quality(row)
                or not preserves_quality(child_rows[row["handle"]])
            ):
                previous[row["handle"]] = row
    details = []
    for handle, before in sorted(previous.items()):
        after = child_rows.get(handle)
        old = before["checkpoint"]
        new = after["checkpoint"] if after is not None else None
        if after is None:
            movement = "unmeasured"
        elif any(r.get("fault") or r.get("exhausted") for r in (before, after)):
            movement = "indeterminate"
        elif old == new:
            movement = "unchanged"
        elif new == 0:
            movement = "continued_to_native"
        elif old == 0 or new < old:
            movement = "earlier_stop"
        else:
            movement = "later_stop"
        details.append(
            {
                "handle": handle,
                "filter": before["filter"],
                "panel": after.get("panel", "development") if after is not None else "unmeasured",
                "parent_checkpoint": old,
                "child_checkpoint": new,
                "decision": movement,
                "parent_losses": quality_losses(before),
                "child_losses": quality_losses(after) if after is not None else None,
                "parent_request_id": before["request_id"],
            }
        )
    return details


def record_stop_changes(controller, parent_id, child_id, *, paired):
    from collections import Counter

    child = controller.state["candidates"][child_id]
    request = child["screen_result"]["request_id"]
    details = compare_failed_stops(controller.state, parent_id, child_id, paired)
    # Put persistent failures first in the limited context, including displaced unsafe stops.
    details.sort(
        key=lambda r: (
            not bool(r["child_losses"]),
            r["decision"] != "unchanged",
            r["panel"] != "original_failures",
            r["handle"],
        )
    )
    relative = f"evidence/{request}/stop-changes-{child_id}.json"
    summary = {
        "parent": parent_id,
        "child": child_id,
        "paired": paired,
        "compared_parent_failures": sum(
            bool(r["parent_losses"]) and r["child_losses"] is not None for r in details
        ),
        "parent_failure_decisions": dict(
            Counter(r["decision"] for r in details if r["parent_losses"])
        ),
        "artifact": relative,
    }
    write(
        controller.root / "agent" / relative, {**summary, "request_id": request, "cases": details}
    )
    # Show both changed and unchanged cases when the full table exceeds the preview.
    sample = []
    for movement in (
        "unchanged",
        "continued_to_native",
        "later_stop",
        "earlier_stop",
        "indeterminate",
        "unmeasured",
    ):
        example = next((r for r in details if r["decision"] == movement), None)
        if example is not None:
            sample.append(example)
    sample.extend(r for r in details if r not in sample and len(sample) < 8)
    summary["cases"] = [{k: v for k, v in r.items() if k != "parent_request_id"} for r in sample]
    child["stop_changes"] = summary
    return summary


def repair_cases(result, family, max_loss):
    rows = [r for r in result["quality"] if r["family"] == family]
    if max_loss is not None:
        fresh = [r for r in rows if r.get("panel") != "original_failures"]
        if all(map(intact, rows)) and panel_quality(fresh, max_loss)["recall_pass"]:
            return []
    return rows


def review_abstention(state, disposition, fresh_groups, max_loss=None):
    needs_revision = (
        disposition["status"] == "abstained"
        and not disposition["resource_exit"]
        and fresh_groups > 0
        and not state["revisions"]
    )
    if needs_revision and any(
        bad_stop(row)
        for candidate_id in state["candidates"]
        for result, family in candidate_measurements(state, candidate_id)
        for row in repair_cases(result, family, max_loss)
    ):
        raise ValueError(
            "A measured failure remains to learn from. Call investigate_stop, then "
            "evaluate_revision with a changed policy before voluntary abstention."
        )
    disposition["fresh_development_groups_remaining"] = fresh_groups
    disposition["targeted_investigations"] = len(state["investigations"])
    disposition["evaluated_revisions"] = len(state["revisions"])
