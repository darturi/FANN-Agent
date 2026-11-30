"""Paired native/arm timings with a sealed choice of query order."""

import random
from collections import defaultdict

import numpy as np

from .core import MIXED_TIMING, digest


def _sample(case, arm, order, result, native, warm, block, reader, blocks, handle_digest, design):
    return {
        "phase": "sample",
        "handle": case["handle"],
        "group": case["group"],
        "filter": case["filter"],
        "role": case["role"],
        "block": block,
        "reader": reader,
        "family": arm,
        "request_ns": result["request_ns"],
        "native_ns": native["request_ns"],
        "native_ordinal": native["query_ordinal"],
        "pair_order": order,
        "measurement_design": design,
        "query_ordinal": result["query_ordinal"],
        "case_warmup_ns": warm["request_ns"],
        "case_warmup_ordinal": warm["query_ordinal"],
        "declared_blocks": blocks,
        "declared_handles_sha256": handle_digest,
    }


def _mixed_samples(cases, families, execute, rng, block, blocks, hashes):
    """Cycle through distinct vectors between the two readings of each query."""
    reader = block % 4
    grouped = defaultdict(list)
    for case in cases:
        grouped[case["group"]].append(case)
    groups = list(grouped)
    rng.shuffle(groups)
    by_filter = defaultdict(list)
    for cases_for_group in grouped.values():
        rng.shuffle(cases_for_group)
        for case in cases_for_group:
            by_filter[case["filter"]].append(case["handle"])
    native_first = set()
    for handles in by_filter.values():
        for arm in hashes:
            eligible = list(handles)
            rng.shuffle(eligible)
            nfirst = (len(eligible) + rng.randrange(2)) // 2
            native_first.update((h, arm) for h in eligible[:nfirst])

    # Evenly sized batches avoid leaving a single vector at the end.
    count = (len(groups) + 15) // 16
    for condition_index in range(len(grouped[groups[0]])):
        for batch_index in range(count):
            selected = groups[
                batch_index * len(groups) // count : (batch_index + 1) * len(groups) // count
            ]
            batch = [grouped[g][condition_index] for g in selected]
            arms = [list(families(c)) for c in batch]
            for names in arms:
                rng.shuffle(names)
            warm = [execute(c, "native", reader) for c in batch]
            for slot in range(len(arms[0])):
                earlier = []
                for case, names in zip(batch, arms, strict=True):
                    arm = names[slot]
                    first = "native" if (case["handle"], arm) in native_first else arm
                    earlier.append(execute(case, first, reader))
                for i, case in enumerate(batch):
                    arm = arms[i][slot]
                    baseline_first = (case["handle"], arm) in native_first
                    order = ["native", arm] if baseline_first else [arm, "native"]
                    later = execute(case, order[1], reader)
                    result, native = (later, earlier[i]) if baseline_first else (earlier[i], later)
                    yield {
                        **_sample(
                            case,
                            arm,
                            order,
                            result,
                            native,
                            warm[i],
                            block,
                            reader,
                            blocks,
                            hashes[arm],
                            MIXED_TIMING,
                        ),
                        "intervening_vectors": len(batch) - 1,
                    }


def measure(cases, families, execute, seed, blocks=2, *, design=None):
    if design not in (None, MIXED_TIMING):
        raise ValueError("unknown timing design")
    if blocks < 2 or blocks > 6:
        raise ValueError("two to six predeclared independent timing blocks required")
    records = []
    declarations = defaultdict(set)
    for case in cases:
        for family in families(case):
            declarations[family].add(case["handle"])
    if design == MIXED_TIMING:
        filters_by_group = defaultdict(set)
        for case in cases:
            filters_by_group[case["group"]].add(case["filter"])
        conditions = {case["filter"] for case in cases}
        if (
            len(filters_by_group) < 2
            or any(v != conditions for v in filters_by_group.values())
            or len(filters_by_group) * len(conditions) != len(cases)
        ):
            raise ValueError("mixed timing requires a balanced panel of at least two vectors")
        if not declarations or any(len(handles) != len(cases) for handles in declarations.values()):
            raise ValueError("mixed timing requires the same comparison arms across cases")
    declaration_hashes = {f: digest(sorted(h)) for f, h in declarations.items()}
    for block in range(blocks):
        rng = random.Random(seed + 104729 * block)
        order = list(cases)
        rng.shuffle(order)
        warmups = {}
        for case in order:
            for arm in ["native", *families(case)]:
                warmups.setdefault((case["filter"], arm), case)
        warmup_order = list(warmups.items())
        rng.shuffle(warmup_order)
        for (_, arm), case in warmup_order:
            sample = execute(case, arm, block % 4)
            records.append(
                {
                    "phase": "warmup",
                    "block": block,
                    "family": arm,
                    "handle": case["handle"],
                    "filter": case["filter"],
                    "request_ns": sample["request_ns"],
                    "query_ordinal": sample["query_ordinal"],
                }
            )
        if design == MIXED_TIMING:
            records.extend(
                _mixed_samples(order, families, execute, rng, block, blocks, declaration_hashes)
            )
            continue
        for case in order:
            arms = list(families(case))
            rng.shuffle(arms)
            # Keep both members of each randomized pair on the same reader.
            reader = block % 4
            warm = execute(case, "native", reader)
            for arm in arms:
                # Cache settling takes several executions on the real graph.
                # Never always put the baseline at the earlier/slower position.
                order = ["native", arm]
                rng.shuffle(order)
                pair = {name: execute(case, name, reader) for name in order}
                result, native = pair[arm], pair["native"]
                records.append(
                    _sample(
                        case,
                        arm,
                        order,
                        result,
                        native,
                        warm,
                        block,
                        reader,
                        blocks,
                        declaration_hashes[arm],
                        "adjacent_randomized_pair_v1",
                    )
                )
    return records


def _estimate(rows, draws, seed):
    groups, blocks = sorted({r["group"] for r in rows}), sorted({r["block"] for r in rows})
    if len(groups) < 2 or len(blocks) < 2:
        return {"status": "insufficient_clusters"}
    values = np.empty((len(groups), len(blocks), 2))
    cells = defaultdict(list)
    for r in rows:
        cells[r["group"], r["block"]].append(r)
    for gi, group in enumerate(groups):
        for bi, block in enumerate(blocks):
            cell = cells[group, block]
            if not cell:
                raise ValueError("incomplete timing block; do not rank partial returns")
            values[gi, bi] = [
                np.mean([r["request_ns"] for r in cell]),
                np.mean([r["native_ns"] for r in cell]),
            ]
    rng = np.random.default_rng(seed)
    ratios = []
    for offset in range(0, draws, 128):
        count = min(128, draws - offset)
        gs = rng.integers(0, len(groups), (count, len(groups)))
        bs = rng.integers(0, len(blocks), (count, len(blocks)))
        sampled = values[gs[:, :, None], bs[:, None, :]].mean(axis=(1, 2))
        ratios.extend((sampled[:, 0] / sampled[:, 1]).tolist())
    ratio = float(values[:, :, 0].mean() / values[:, :, 1].mean())
    return {
        "status": "estimated",
        "ratio": ratio,
        "savings_percent": 100 * (1 - ratio),
        "ci95": np.quantile(ratios, [0.025, 0.975]).tolist(),
        "ci90": np.quantile(ratios, [0.05, 0.95]).tolist(),
        "groups": len(groups),
        "blocks": len(blocks),
    }


def _within_margin(estimate, margin):
    return (
        estimate.get("status") == "estimated"
        and estimate["ci90"][0] >= 1 - margin
        and estimate["ci90"][1] <= 1 + margin
    )


def workload_estimate(estimate, share):
    """The unchanged native-only share contributes the same time to both arms."""
    if estimate.get("status") != "estimated" or share == 1:
        return estimate
    ratio = 1 - share * (1 - estimate["ratio"])
    return {
        **estimate,
        "ratio": ratio,
        "savings_percent": share * estimate["savings_percent"],
        "ci95": [1 - share * (1 - value) for value in estimate["ci95"]],
        "ci90": [1 - share * (1 - value) for value in estimate["ci90"]],
    }


def summarize(
    records,
    draws=10000,
    tolerance=0.02,
    seed=0,
    *,
    per_filter_margin=None,
    optimizable_latency_share=1,
):
    """Resample vector groups and measurement blocks together for paired ratios."""
    records = [r for r in records if r.get("phase", "sample") == "sample"]
    result = {
        "families": {},
        "controls_pass": False,
        "interpretation": (
            "Conditional on this allocation; resamples groups and blocks. All samples retained."
        ),
    }
    if not records:
        return result
    designs = {r.get("measurement_design", "adjacent_randomized_pair_v1") for r in records}
    if len(designs) != 1:
        raise ValueError("cannot pool different measurement designs")
    result["measurement_design"] = designs.pop()
    if result["measurement_design"] == MIXED_TIMING:
        for row in records:
            distance = row["query_ordinal"] - row["native_ordinal"]
            expected_order = (
                ["native", row["family"]] if distance > 0 else [row["family"], "native"]
            )
            if (
                row.get("intervening_vectors", 0) < 1
                or abs(distance) != row["intervening_vectors"] + 1
                or row["pair_order"] != expected_order
            ):
                raise ValueError("invalid interleaved timing order or spacing")
    expected_blocks = set(range(records[0]["declared_blocks"]))
    expected_filters = {r["filter"] for r in records}
    if any(r["declared_blocks"] != len(expected_blocks) for r in records):
        raise ValueError("inconsistent timing declaration")
    for family in {r["family"] for r in records}:
        chosen = [r for r in records if r["family"] == family]
        keys = {(r["handle"], r["block"]) for r in chosen}
        handles = {r["handle"] for r in chosen}
        expected_hash = digest(sorted(handles))
        if any(r["declared_handles_sha256"] != expected_hash for r in chosen):
            raise ValueError("incomplete declared timing panel")
        if len(keys) != len(chosen) or keys != {(h, b) for h in handles for b in expected_blocks}:
            raise ValueError("incomplete or duplicate timing block; do not rank partial returns")
        filters_by_group = defaultdict(set)
        for r in chosen:
            filters_by_group[r["group"]].add(r["filter"])
        if any(v != expected_filters for v in filters_by_group.values()):
            raise ValueError("incomplete filter coverage")
    for family in sorted({r["family"] for r in records}):
        selected = [r for r in records if r["family"] == family]
        scopes = {"all": selected}
        scopes.update(
            {
                str(t): [r for r in selected if r["filter"] == t]
                for t in {r["filter"] for r in selected}
            }
        )
        estimates = {}
        for name, rows in scopes.items():
            estimates[name] = _estimate(rows, draws, seed)
        if optimizable_latency_share != 1 and family.startswith("candidate:"):
            estimates["workload"] = workload_estimate(estimates["all"], optimizable_latency_share)
        result["families"][family] = estimates
    order_diagnostics = {}
    for family in ("clone", "empty"):
        samples = [r for r in records if r["family"] == family and "pair_order" in r]
        if not samples:
            continue
        by_first = {}
        totals = [0, 0]
        for first in ("native", family):
            ordered = [r for r in samples if r["pair_order"][0] == first]
            if ordered:
                native_ns = sum(r["native_ns"] for r in ordered)
                arm_ns = sum(r["request_ns"] for r in ordered)
                by_first[first] = {"pairs": len(ordered), "arm_over_native": arm_ns / native_ns}
                totals[0] += native_ns if first == "native" else arm_ns
                totals[1] += arm_ns if first == "native" else native_ns
        order_diagnostics[family] = {
            "by_first": by_first,
            "second_over_first": totals[1] / totals[0],
        }
    if order_diagnostics:
        result["control_order"] = order_diagnostics
    control_scopes = {f: result["families"].get(f, {}) for f in ("clone", "empty")}
    controls = [
        value
        for scopes in control_scopes.values()
        for scope, value in scopes.items()
        if scope == "all" or per_filter_margin is None
    ]
    result["controls_pass"] = (
        all(control_scopes.values())
        and bool(controls)
        and all(_within_margin(v, tolerance) for v in controls)
    )
    if per_filter_margin is not None:
        result["per_filter_controls"] = {
            "margin": per_filter_margin,
            "families": {
                family: {
                    scope: {
                        "ratio": estimate.get("ratio"),
                        "ci90": estimate.get("ci90"),
                        "within_margin": _within_margin(estimate, per_filter_margin),
                    }
                    for scope, estimate in scopes.items()
                    if scope != "all"
                }
                for family, scopes in control_scopes.items()
            },
        }
    if result["measurement_design"] == MIXED_TIMING and "clone" in result["families"]:
        # A clone uses native SQL in both positions. Test the ordering itself
        # so that balanced directions cannot conceal a large repeat benefit.
        clone_by_position = []
        for r in records:
            if r["family"] == "clone":
                native_first = r["pair_order"][0] == "native"
                first, second = r["native_ns"], r["request_ns"]
                if not native_first:
                    first, second = second, first
                clone_by_position.append({**r, "request_ns": second, "native_ns": first})
        position = _estimate(clone_by_position, draws, seed)
        overall = [result["families"].get(f, {}).get("all", {}) for f in ("clone", "empty")]
        margin = 0.01
        precision_pass = all(_within_margin(v, margin) for v in [*overall, position])
        result["small_effect_controls"] = {
            "overall_tolerance": margin,
            "clone_second_over_first": position,
            "pass": precision_pass,
        }
        result["controls_pass"] = result["controls_pass"] and precision_pass
    # Matched continuation is paired to the candidate using the identical query/block cells.
    for family in list(result["families"]):
        if not family.startswith("candidate:"):
            continue
        matched = "matched:" + family.split(":", 1)[1]
        by_key = {(r["handle"], r["block"]): r for r in records if r["family"] == matched}
        paired = [
            {**r, "family": "paired", "native_ns": by_key[r["handle"], r["block"]]["request_ns"]}
            for r in records
            if r["family"] == family
        ]
        result["families"][family]["matched"] = _estimate(paired, draws, seed)
    return result
