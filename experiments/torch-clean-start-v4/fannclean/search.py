"""Search progress and evidence-based stopping, separate from final policy validity."""

from .core import FILTERS, digest
from .feedback import panel_quality


def structure(policy):
    def node(value):
        if isinstance(value, list):
            return [value[0], *[node(v) for v in value[1:]]]
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return "number"
        return value

    # Operator/feature vocabulary and register usage are deliberately conservative
    # evidence of structural diversity, not a claim of exhaustive search.
    def vocabulary(value):
        if isinstance(value, list):
            if (
                len(value) == 4
                and value[0] == "if"
                and isinstance(value[1], list)
                and value[1][:2] == ["eq", ["feature", "checkpoint"]]
            ):
                return vocabulary(value[2]) | vocabulary(value[3])
            return {
                digest(node(value)),
                *(v for x in value if isinstance(x, list) for v in vocabulary(x)),
            }
        return set()

    return digest(
        {
            "slots": policy["state_slots"],
            "shapes": sorted(
                {
                    v
                    for p in policy["programs"].values()
                    for x in [p["root"], *p["updates"].values()]
                    for v in vocabulary(x)
                    if v
                }
            ),
        }
    )


def quality_ok(result, family, max_loss=None):
    rows = [r for r in result["quality"] if r["family"] == family]
    if max_loss is None:
        max_loss = result.get("max_relative_mean_recall_loss")
    return panel_quality(rows, max_loss)["quality_pass"]


def _confirmed_quality(result, family, max_loss):
    return (
        result.get("full_quality", False)
        and quality_ok(result, family, max_loss)
        and any(r["checkpoint"] > 0 for r in result["quality"] if r["family"] == family)
    )


def qualified(result, family, max_loss=None):
    timing = result.get("timing") or {}
    estimate = timing.get("families", {}).get(family, {})
    return (
        _confirmed_quality(result, family, max_loss)
        and timing.get("controls_pass", False)
        and estimate.get("all", {}).get("ci95", [0, 2])[1] < 1
        and estimate.get("matched", {}).get("ci95", [0, 2])[1] < 1
    )


def native_timing(timing, family):
    estimates = timing.get("families", {}).get(family, {})
    return estimates.get("workload", estimates.get("all", {}))


def confirmation_rank(result, max_loss):
    if result and qualified(result, "candidate:0", max_loss):
        # All candidates share the same native-only traffic, so the measured
        # panel ratios preserve the ranking even for a very small traffic share.
        estimate = result["timing"]["families"]["candidate:0"]["all"]
        return estimate["ci95"][1], estimate["ratio"]
    return (float("inf"), float("inf"))


def best_qualified(state, max_loss):
    confirmed = (
        (confirmation_rank(c.get("confirmation"), max_loss), key)
        for key, c in state["candidates"].items()
    )
    return min(
        (entry for entry in confirmed if entry[0][0] < 1),
        key=lambda entry: entry[0],
        default=(None, None),
    )[1]


def coverage_complete(state, limits, conditions=FILTERS):
    rounds = sum(r["status"] == "complete" for r in state["rounds"])
    return rounds >= limits.minimum_rounds and set(state.get("observed_filters", [])) == set(
        conditions
    )


def stopping_review(
    state,
    limits,
    candidate_id,
    report,
    resources,
    max_loss=None,
    *,
    freeze_latency_target=None,
    preserve_unqualified_nomination=False,
    target_free=False,
    conditions=FILTERS,
):
    required = {
        "alternatives_considered",
        "acquisition_coverage",
        "cost_evidence",
        "why_more_search_not_worth_cost",
        "reason",
    }
    if set(report) != required or any(
        not isinstance(report[k], str) or len(report[k].strip()) < 12 for k in required
    ):
        raise ValueError("provide a substantive search/stopping report for all required fields")
    structures = {
        c["structure"]
        for c in state["candidates"].values()
        if c.get("screened") and c["policy"]["programs"]
    }
    exhausted = (
        resources["discovery_queries_remaining"] < resources["minimum_action_queries"]
        or resources["discovery_seconds_remaining"] <= 60
        or resources.get("model_exhausted", False)
        or (
            resources["discovery_queries_remaining"]
            < resources.get("minimum_confirmation_queries", 0)
            and not any(
                c.get("confirmation") and qualified(c["confirmation"], "candidate:0", max_loss)
                for c in state["candidates"].values()
            )
        )
    )
    development_freeze = target_free or freeze_latency_target is not None
    adequate = coverage_complete(state, limits, conditions) and (
        development_freeze or len(structures) >= limits.minimum_structures
    )
    if not adequate and (not exhausted or (development_freeze and candidate_id)):
        if development_freeze:
            raise ValueError("finish requires multiple completed rounds and all-condition evidence")
        raise ValueError(
            "search stopped prematurely: budget/time remains and "
            "multiple rounds/structures and all-condition evidence have not been evaluated"
        )
    status = "abstained"
    if target_free and (best := best_qualified(state, max_loss)) and candidate_id != best:
        raise ValueError(f"Finish with the best qualified policy ({best}) or continue discovery.")
    if candidate_id is not None:
        candidate = state["candidates"].get(candidate_id, {})
        confirmation = candidate.get("confirmation")
        timing_qualified = bool(confirmation and qualified(confirmation, "candidate:0", max_loss))
        can_nominate = (
            preserve_unqualified_nomination
            and confirmation
            and _confirmed_quality(confirmation, "candidate:0", max_loss)
        )
        if not (timing_qualified or can_nominate):
            raise ValueError(
                "freeze requires full confirmation within the recall budget, preserved counts, "
                "fault-free execution and passing timing controls"
            )
        timing = confirmation.get("timing") or {}
        if freeze_latency_target is not None:
            estimate = native_timing(timing, "candidate:0")
            if not estimate.get("ratio", 1) <= 1 - freeze_latency_target:
                raise ValueError("development mean latency reduction is below the freeze target")
        status = "policy_frozen" if timing_qualified else "policy_nominated"
    disposition = {
        "status": status,
        "search_coverage_requirement_met": adequate,
        "resource_exit": exhausted,
        "report": report,
        "candidate_id": candidate_id,
    }
    if development_freeze:
        disposition["screened_rule_structures"] = len(structures)
        if candidate_id is not None:
            disposition["selected_by"] = "agent"
            if preserve_unqualified_nomination or target_free:
                disposition["policy_sha256"] = digest(candidate["policy"])
                disposition["development_confirmation_request_id"] = confirmation["request_id"]
    return disposition
