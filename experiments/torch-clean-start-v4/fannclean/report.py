"""Private post-freeze reporting; never available as an agent tool."""

from pathlib import Path

from .comparison import target_free_discovery
from .core import Limits, digest, final_inputs, read, write
from .feedback import first_stop_summary
from .timing import summarize


def analyze(root, final_manifest=None):
    root = Path(root)
    config = read(root / "config.json")
    limits = Limits(**config["limits"])
    identity = read(root / "private/final-started.json")["request_id"]
    directory = root / "private/requests" / identity
    response = read(directory / "response.json")
    if not response.get("final_complete") or not response.get("private_cleanup_verified"):
        raise ValueError("partial final returns cannot yield a comparison")
    quality, timing = read(directory / "quality.json"), read(directory / "timing.json")
    cases = read(root / "private/cases.json")
    paired = config.get("comparison")
    share = (paired or {}).get("optimizable_latency_share", 1)
    blocks = (paired or {}).get("final_blocks", 2)
    if paired:
        cases = [c for c in cases if c["role"] == "test"]
    primary = [r for r in timing if r["phase"] == "sample"]
    if (
        paired
        and "timing_design" in paired
        and any(r.get("measurement_design") != paired["timing_design"] for r in primary)
    ):
        raise ValueError("final measurements must match the sealed timing design")
    expected_families = {"candidate:0", "matched:0", "clone", "empty"}
    if (paired or {}).get("reference_policy_sha256"):
        expected_families.add("oracle_test")
    if not paired:
        expected_families.update(("oracle_full", "oracle_test"))
    if {r["family"] for r in primary} != expected_families:
        raise ValueError("incomplete final timing families")
    for family in expected_families:
        expected_handles = {
            c["handle"] for c in cases if family != "oracle_test" or c["role"] == "test"
        }
        rows = [r for r in primary if r["family"] == family]
        expected_hash = digest(sorted(expected_handles))
        if (
            len(rows) != len(expected_handles) * blocks
            or {(r["handle"], r["block"]) for r in rows}
            != {(h, b) for h in expected_handles for b in range(blocks)}
            or any(
                r["declared_handles_sha256"] != expected_hash or r["declared_blocks"] != blocks
                for r in rows
            )
        ):
            raise ValueError("incomplete declared final timing panel")
    freeze = final_inputs(root, manifest=final_manifest)["freeze"]
    result = {
        "run_id": config["run_id"],
        "agent_freeze_sha256": digest(freeze),
        "agent_disposition": freeze["disposition"],
        "test_feedback_returned_to_agent": False,
        "cohorts": {},
        "limitations": [
            "Single allocation; intervals condition on the selected policy and "
            "omit adaptive selection and allocation variability.",
            *(
                []
                if paired
                else [
                    "Hindsight oracle references were fitted on their reported cohorts; "
                    "the agent acquired development evidence only.",
                    "Full workload includes development cases. Recall and result-count "
                    "preservation are assessed separately.",
                ]
            ),
            "Every quality case receives a compiled/reference VM decision audit. "
            "Independent forced-prefix output checks use predeclared 16-vector "
            "panels per policy/cohort; raw quality and timing still cover every case.",
        ],
    }
    ledger = read(root / "private/query-ledger.json")
    result["accounting"] = {
        "queries_charged": ledger["charged"],
        "ann_queries": sum(r["operations"].get("ann", 0) for r in ledger["requests"].values()),
        "exact_queries": sum(r["operations"].get("exact", 0) for r in ledger["requests"].values()),
        "unsettled_requests": sum(r["status"] != "settled" for r in ledger["requests"].values()),
        "discovery_queries": sum(
            v["actual"] for k, v in ledger["requests"].items() if k != identity
        ),
    }
    for scope in ("held_out",) if paired else ("held_out", "full"):
        selected = [r for r in cases if scope == "full" or r["role"] == "test"]
        handles = {r["handle"] for r in selected}
        oracle = "oracle_test" if scope == "held_out" else "oracle_full"
        families = {"candidate:0", "matched:0", "clone", "empty", oracle}
        families &= expected_families
        scope_hash = digest(sorted(handles))
        samples = [
            {**r, "declared_handles_sha256": scope_hash}
            for r in timing
            if r.get("phase") == "sample" and r["handle"] in handles and r["family"] in families
        ]
        estimates = summarize(
            samples,
            limits.bootstrap_draws,
            limits.control_tolerance,
            int(identity[:8], 16),
            per_filter_margin=(paired or {}).get("per_filter_timing_margin"),
            optimizable_latency_share=share,
        )
        outcomes = {}
        scope_rows = [r for r in quality if r["handle"] in handles and r["family"] in families]
        coverage_by_family = first_stop_summary(
            scope_rows,
            samples,
            default_panel=scope,
            max_loss=config.get("max_relative_mean_recall_loss"),
        ).get(scope, {})
        for family in ("candidate:0", oracle) if oracle in families else ("candidate:0",):
            rows = [r for r in scope_rows if r["family"] == family]
            if len(rows) != len(handles) or {r["handle"] for r in rows} != handles:
                raise ValueError("incomplete/duplicate final quality cohort")
            coverage = coverage_by_family[family]["all"]
            recall_losses = coverage["recall_losses"]
            count_losses = coverage["result_count_losses"]
            faults = coverage["resource_fault_cases"]
            outcomes[family] = {
                **{
                    k: coverage[k]
                    for k in (
                        "native_mean_recall",
                        "policy_mean_recall",
                        "relative_mean_recall_loss",
                        "max_relative_mean_recall_loss",
                        "quality_pass",
                    )
                },
                "recall_loss_cases": recall_losses,
                "count_loss_cases": count_losses,
                "resource_fault_cases": faults,
                "stopped_cases": coverage["early_stops"],
                "safe_stop_cases": coverage["safe_stops"],
                "paired_native_time": coverage["paired"],
                "independent_forced_prefix_audits": sum(
                    r.get("independent_forced_prefix_audit", False) for r in rows
                ),
                "strict_quality_pass": not (recall_losses or count_losses or faults),
            }
        agent = estimates["families"]["candidate:0"]["all"]
        qualified = (
            estimates["controls_pass"]
            and outcomes["candidate:0"]["quality_pass"]
            and outcomes["candidate:0"]["stopped_cases"] > 0
            and agent.get("ci95", [0, 2])[1] < 1
            and estimates["families"]["candidate:0"]["matched"].get("ci95", [0, 2])[1] < 1
            and result["agent_disposition"]["status"] == "policy_frozen"
        )
        result["cohorts"][scope] = {
            "cases": len(handles),
            "quality": outcomes,
            "timing": estimates,
            "qualified_agent_win": bool(qualified),
            "latency_descriptive_if_controls_fail": True,
        }
        if (paired or {}).get("reference_policy_sha256") or target_free_discovery(paired or {}):
            from .independent import comparison_result

            result["cohorts"][scope]["independent_discovery"] = comparison_result(
                samples,
                scope_rows,
                qualified,
                paired.get("latency_reduction_target"),
                config["max_relative_mean_recall_loss"],
                limits.bootstrap_draws,
                int(identity[:8], 16),
                optimizable_latency_share=share,
            )
        if not paired:
            reference = estimates["families"][oracle]["all"]
            result["cohorts"][scope].update(
                gap_percentage_points=(
                    reference["savings_percent"] - agent["savings_percent"]
                    if "savings_percent" in reference and "savings_percent" in agent
                    else None
                ),
                oracle_is_strict_quality_comparator=outcomes[oracle]["strict_quality_pass"],
            )
    write(root / "private/final-report.json", result)
    return result
