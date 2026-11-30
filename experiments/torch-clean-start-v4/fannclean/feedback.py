"""First-stop coverage, measured on the panel used for each policy."""

from collections import defaultdict

from .recall import recall_metrics


def intact(row):
    return row["count"] >= row["native_count"] and not (row.get("fault") or row.get("exhausted"))


def panel_quality(rows, max_loss):
    metrics = recall_metrics([(r["native_recall"], r["recall"]) for r in rows], max_loss)
    return {
        **metrics,
        "max_relative_mean_recall_loss": max_loss,
        "quality_pass": metrics["recall_pass"] and all(map(intact, rows)),
    }


def preserves_quality(row):
    return row["recall"] + 1e-12 >= row["native_recall"] and intact(row)


def panel_summary(rows, pairs, max_loss):
    safe_stops = [r for r in rows if r["checkpoint"] > 0 and preserves_quality(r)]
    # A cached native reference supplies one diagnostic weight per case.
    # Older quality records can still be inspected using their timing pairs.
    has_weights = all(r.get("native_reference_ns") is not None for r in rows)
    total = sum(r["native_reference_ns"] for r in rows) if has_weights else None
    covered = sum(r["native_reference_ns"] for r in safe_stops) if has_weights else None
    summary = {
        **panel_quality(rows, max_loss),
        "cases": len(rows),
        "groups": len({r["group"] for r in rows}),
        "early_stops": sum(r["checkpoint"] > 0 for r in rows),
        "safe_stops": len(safe_stops),
        "recall_losses": sum(r["recall"] + 1e-12 < r["native_recall"] for r in rows),
        "result_count_losses": sum(r["count"] < r["native_count"] for r in rows),
        "resource_fault_cases": sum(bool(r.get("fault") or r.get("exhausted")) for r in rows),
        "native_reference_ns": total,
        "safe_stop_native_reference_ns": covered,
        "safe_stop_native_reference_pct": 100 * covered / total if total else None,
        "stop_native_reference_pct": (
            100 * sum(r["native_reference_ns"] for r in rows if r["checkpoint"] > 0) / total
            if total
            else None
        ),
    }
    if all(
        r.get("native_layer0_work") is not None and r.get("policy_layer0_work") is not None
        for r in rows
    ):
        native_work = sum(r["native_layer0_work"] for r in rows)
        policy_work = sum(r["policy_layer0_work"] for r in rows)
        summary.update(
            native_distance_evaluations=native_work,
            policy_distance_evaluations=policy_work,
            distance_evaluations_saved=native_work - policy_work,
        )
    # Confirmation can time a subset. Each timing denominator uses only its own
    # candidate/native pairs. Warmups, controls and other families contribute zero rows.
    native_ns = safe_native_ns = sample_count = 0
    contribution = {"safe_stop": 0, "unsafe_stop": 0, "continuation": 0}
    for row in rows:
        outcome = "continuation"
        if row["checkpoint"] > 0:
            outcome = "safe_stop" if preserves_quality(row) else "unsafe_stop"
        for sample in pairs.get((row["family"], row["handle"]), ()):
            weight = sample["native_ns"]
            native_ns += weight
            if outcome == "safe_stop":
                safe_native_ns += weight
            contribution[outcome] += weight - sample["request_ns"]
            sample_count += 1
    if sample_count:
        summary["paired"] = {
            "samples": sample_count,
            "native_ns": native_ns,
            "safe_stop_native_ns": safe_native_ns,
            "safe_stop_native_pct": 100 * safe_native_ns / native_ns,
            "net_savings_percentage_points": {
                key: 100 * delta / native_ns for key, delta in contribution.items()
            },
        }
    return summary


def first_stop_summary(quality, samples, *, default_panel="development", max_loss=None):
    panels = defaultdict(lambda: defaultdict(list))
    for row in quality:
        panels[row.get("panel", default_panel)][row["family"]].append(row)
    pairs = defaultdict(list)
    for sample in samples:
        if sample["phase"] == "sample":
            pairs[sample["family"], sample["handle"]].append(sample)
    result = {}
    for panel, families in panels.items():
        result[panel] = {}
        for family, rows in families.items():
            filters = defaultdict(list)
            for row in rows:
                filters[row["filter"]].append(row)
            overall = panel_summary(rows, pairs, max_loss)
            overall["example_failure_handles"] = [
                row["handle"] for row in rows if not preserves_quality(row)
            ][:4]
            result[panel][family] = {
                "all": overall,
                "by_filter": {
                    str(t): panel_summary(cases, pairs, max_loss) for t, cases in filters.items()
                },
            }
    return result
