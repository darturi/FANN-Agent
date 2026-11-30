"""Post-freeze attribution on common vector/filter/block cells."""

from collections import defaultdict
from statistics import mean

import numpy as np

from .timing import _estimate, workload_estimate


def comparison_result(
    samples,
    quality,
    qualified,
    latency_goal,
    recall_limit,
    draws,
    seed,
    *,
    optimizable_latency_share=1,
):
    def partner_key(row):
        return row["handle"], row["block"]

    reference = {partner_key(r): r for r in samples if r["family"] == "oracle_test"}
    agent = [r for r in samples if r["family"] == "candidate:0"]
    if not agent or (reference and {partner_key(r) for r in agent} != set(reference)):
        raise ValueError("agent and fixed reference require identical timing cells")
    common_agent, common_reference, direct = [], [], []
    for r in agent:
        if not reference:
            common_agent.append(r)
            continue
        ref = reference[partner_key(r)]
        native = (r["native_ns"] + ref["native_ns"]) / 2
        common_agent.append({**r, "native_ns": native})
        common_reference.append({**ref, "native_ns": native})
        direct.append({**r, "native_ns": ref["request_ns"]})
    eligible_latency = {"agent_vs_native": _estimate(common_agent, draws, seed)}
    if reference:
        eligible_latency["reference_vs_native"] = _estimate(common_reference, draws, seed)
        eligible_latency["agent_vs_reference"] = _estimate(direct, draws, seed)
    latency = {
        key: workload_estimate(value, optimizable_latency_share)
        for key, value in eligible_latency.items()
    }
    if reference and optimizable_latency_share < 1:
        # A common native-only component is added to both policies. The direct
        # ratio's denominator is the incumbent, rather than native latency.
        bypass = (1 - optimizable_latency_share) / optimizable_latency_share
        mixed = []
        for row, candidate in zip(direct, common_agent, strict=True):
            unchanged = bypass * candidate["native_ns"]
            mixed.append(
                {
                    **row,
                    "request_ns": row["request_ns"] + unchanged,
                    "native_ns": row["native_ns"] + unchanged,
                }
            )
        latency["agent_vs_reference"] = _estimate(mixed, draws, seed)
    groups = defaultdict(list)
    rq = {r["handle"]: r for r in quality if r["family"] == "oracle_test"}
    for r in quality:
        if r["family"] == "candidate:0":
            ref = rq[r["handle"]] if reference else r
            if reference and (
                r["native_recall"] != ref["native_recall"]
                or r["native_count"] != ref["native_count"]
            ):
                raise ValueError("quality references must agree for each case")
            groups[r["group"]].append([r["native_recall"], r["recall"], ref["recall"]])
    cells = np.array([np.mean(groups[g], axis=0) for g in sorted(groups)])
    native_r, agent_r, ref_r = cells.mean(axis=0)
    rng = np.random.default_rng(1124)
    loss_samples = []
    for start in range(0, draws, 128):
        sampled = rng.integers(len(cells), size=(min(128, draws - start), len(cells)))
        native, policy, _ = cells[sampled].mean(axis=1).T
        if (native > 0).all():
            loss_samples.extend((1 - policy / native).tolist())
    loss = float(1 - agent_r / native_r) if native_r else None
    loss_ci = (
        np.quantile(loss_samples, [0.025, 0.975]).tolist() if len(loss_samples) == draws else None
    )
    est = latency["agent_vs_native"]
    quality_supported = bool(qualified and loss_ci and loss_ci[1] <= recall_limit)
    positive_gain_confirmed = bool(
        quality_supported and eligible_latency["agent_vs_native"]["ci95"][1] < 1
    )
    point_pass = bool(
        qualified
        and loss is not None
        and loss <= recall_limit
        and (latency_goal is None or est["ratio"] <= 1 - latency_goal)
    )
    return {
        "timing": latency,
        **(
            {
                "eligible_traffic_timing": eligible_latency,
                "optimizable_latency_share": optimizable_latency_share,
            }
            if optimizable_latency_share < 1
            else {}
        ),
        "mean_ms": {
            "native": mean(r["native_ns"] for r in common_agent) / 1e6,
            "agent": mean(r["request_ns"] for r in common_agent) / 1e6,
            **(
                {"reference": mean(r["request_ns"] for r in common_reference) / 1e6}
                if reference
                else {}
            ),
        },
        "mean_recall": {
            "native": float(native_r),
            "agent": float(agent_r),
            **({"reference": float(ref_r)} if reference else {}),
        },
        "agent_relative_recall_loss": loss,
        "agent_relative_recall_loss_ci95": loss_ci,
        "qualified_gain_confirmed": positive_gain_confirmed,
        **(
            {
                "agent_improves_on_reference": bool(
                    positive_gain_confirmed and latency["agent_vs_reference"]["ci95"][1] < 1
                )
            }
            if reference
            else {}
        ),
        **(
            {
                "joint_target_met": point_pass,
                "joint_target_confirmed_by_intervals": bool(
                    point_pass and quality_supported and est["ci95"][1] <= 1 - latency_goal
                ),
            }
            if latency_goal is not None
            else {}
        ),
    }
