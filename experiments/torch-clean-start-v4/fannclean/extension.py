"""Fit one additional stopping rule and compare it with the immutable incumbent."""

from collections import Counter, defaultdict
from copy import deepcopy

from fannagent.api.broad_policy import validate

from .core import FILTERS, digest
from .feedback import panel_quality, preserves_quality

POINTS = [32, 64, 96, 128]
CHEAP = ["layer0_distance_evaluations", "frontier_distance"]


def predicate(condition):
    if condition not in FILTERS:
        raise ValueError("unknown filter")
    return "unfiltered" if condition < 0 else f"votes{condition}"


def inactive(parent, condition):
    program = parent["programs"].get(predicate(condition))
    return not program or not program["checkpoints"]


def choose_panels(queries, excluded, seed, condition, nfit, ncompare):
    groups = defaultdict(dict)
    for row in queries:
        if row["group"] not in excluded:
            groups[row["group"]][row["filter"]] = row["handle"]
    ordered = sorted(groups, key=lambda g: digest(["additional-filter", seed, g]))
    if nfit < 2 or not 2 <= ncompare <= 73 or len(ordered) < nfit + ncompare:
        raise ValueError("insufficient fresh development groups for the branch design")
    training, comparison = ordered[:nfit], ordered[nfit : nfit + ncompare]
    return {
        "fit": [groups[g][condition] for g in training],
        "compare": [groups[g][t] for g in comparison for t in FILTERS],
    }


def acquisition(handles):
    return {"kind": "acquire", "handles": handles, "features": CHEAP, "checkpoints": POINTS}


def screen(parent, child, handles, blocks=None):
    payload = {"kind": "screen_quality", "policies": [parent, child], "handles": handles}
    if blocks is not None:
        payload.update(kind="screen", blocks=blocks)
    return payload


def learn(parent, condition, result, handles, max_loss=None):
    """Select one checkpoint and at most one causal feature using group-held-out predictions."""
    from .fit import fit

    validate(parent)
    if not inactive(parent, condition):
        raise ValueError("extension requires an inactive incumbent filter")
    if result["payload_sha256"] != digest(acquisition(handles)) or result["status"] != "complete":
        raise ValueError("expected a completed acquisition for the declared fit panel")
    diagnostics = result["acquisition_diagnostics"]
    if Counter(r["handle"] for r in diagnostics) != Counter(handles):
        raise ValueError("incomplete acquisition panel")
    rows = result["evidence"]
    counts = Counter(r["handle"] for r in rows)
    if any(r["fault"] or r["exhausted"] for r in diagnostics):
        return None, {"reason": "acquisition_resource_failure"}
    if any(counts[r["handle"]] != r["reached_frames"] for r in diagnostics):
        raise ValueError("missing forced labels at reached checkpoints")
    if any(
        r["kind"] != "acquisition"
        or r["filter"] != condition
        or r["handle"] not in handles
        or r["request_id"] != result["request_id"]
        or r["observation_schedule"] != POINTS
        or r["checkpoint"] not in POINTS
        or r["fault"]
        or r["exhausted"]
        or r["label"]["query_ordinal"] <= 0
        or r.get("native_layer0_work") is None
        for r in rows
    ) or len({(r["group"], r["checkpoint"]) for r in rows}) != len(rows):
        raise ValueError("expected executed prefix labels and terminal work for this panel")
    reached = {}
    portfolio = []
    best = None
    winner = None
    for cp in POINTS:
        at = [r for r in rows if r["checkpoint"] == cp]
        safe = sum(r["label"]["safe"] and r["label"]["count_preserving"] for r in at)
        reached[cp] = {
            "reached": len(at),
            "unreached": len(handles) - len(at),
            "safe": safe,
            "unsafe": len(at) - safe,
        }
        for method, feature in [("fixed", "checkpoint"), *(("threshold", f) for f in CHEAP)]:
            if len(at) < 12:
                continue
            fitted = fit(
                at,
                run_id=result["run_id"],
                method=method,
                features=[feature],
                checkpoints=[cp],
                min_leaf=4,
                folds=5,
                max_loss=max_loss,
            )
            stats = fitted["first_stop"]["all"]
            entry = {"checkpoint": cp, "method": method, "feature": feature, **stats}
            portfolio.append(entry)
            if (
                (max_loss is None and stats["recall_losses"])
                or stats["count_losses"]
                or stats["unknown"]
                or stats["stops"] < 4
                or stats["terminal_work_measured_stops"] != stats["stops"]
                or stats["observed_work_saved"] <= 0
            ):
                continue
            # The single-filter fit guides ranking. The seven-filter screen decides eligibility.
            rank = (
                stats.get("recall_pass", True),
                stats["observed_work_saved"],
                stats["stops"],
                method == "fixed",
                -cp,
            )
            if best is None or rank > best:
                best = rank
                winner = (entry, fitted["policy"]["programs"][predicate(condition)])
    summary = {"fit_groups": len(handles), "reached": reached, "portfolio": portfolio}
    if winner is None:
        return None, {**summary, "reason": "no_eligible_rule"}
    entry, program = winner
    child = deepcopy(parent)
    child.update(
        name="incumbent-plus-" + predicate(condition),
        rationale="Incumbent with one additional rule fitted to same-run development labels.",
    )
    child["programs"][predicate(condition)] = program
    return validate(child), {**summary, "selected": entry}


def paired_quality(rows, handles, condition, max_loss=None):
    indexed = {(r["family"], r["handle"]): r for r in rows}
    if (
        len(indexed) != len(rows)
        or len(set(handles)) != len(handles)
        or set(indexed) != {(f, h) for h in handles for f in ("candidate:0", "candidate:1")}
    ):
        raise ValueError("incomplete or duplicated paired quality data")
    cells = defaultdict(list)
    fields = ("checkpoint", "recall", "count", "fault", "exhausted", "policy_layer0_work")
    for handle in handles:
        p, c = (indexed["candidate:" + str(i), handle] for i in range(2))
        if any(
            p[k] != c[k]
            for k in ("group", "filter", "native_recall", "native_count", "native_layer0_work")
        ) or any(r["role"] != "development" for r in (p, c)):
            raise ValueError("inconsistent paired development references")
        if p["filter"] != condition and any(p[k] != c[k] for k in fields):
            raise ValueError("extension changed an inherited filter")
        if p["filter"] == condition and p["checkpoint"]:
            raise ValueError("incumbent already stops on the extension filter")
        for r in (p, c):
            native, work = r.get("native_layer0_work"), r.get("policy_layer0_work")
            if (
                type(native) is not int
                or type(work) is not int
                or not 0 <= work <= native
                or (not r["checkpoint"] and work != native)
            ):
                raise ValueError("missing or inconsistent measured search work")
        cells[p["filter"]].append((p, c))

    def aggregate(pairs):
        stats = Counter(
            cases=len(pairs),
            gained_safe_stops=0,
            retained_safe_stops=0,
            lost_safe_stops=0,
            incremental_distance_evaluations_saved=0,
            native_distance_evaluations=0,
        )
        for p, c in pairs:
            a, b = (bool(r["checkpoint"] and preserves_quality(r)) for r in (p, c))
            stats["gained_safe_stops"] += b and not a
            stats["retained_safe_stops"] += a and b
            stats["lost_safe_stops"] += a and not b
            stats["native_distance_evaluations"] += p["native_layer0_work"]
            stats["incremental_distance_evaluations_saved"] += (
                p["policy_layer0_work"] - c["policy_layer0_work"]
            )
            for name, r in (("incumbent", p), ("extension", c)):
                stats[name + "_recall_losses"] += r["recall"] + 1e-12 < r["native_recall"]
                stats[name + "_count_losses"] += r["count"] < r["native_count"]
                stats[name + "_resource_faults"] += bool(r["fault"] or r["exhausted"])
                stats[name + "_distance_evaluations_saved"] += (
                    r["native_layer0_work"] - r["policy_layer0_work"]
                )
        total = stats["native_distance_evaluations"]
        return {
            **stats,
            "incremental_pct_of_native_work": (
                100 * stats["incremental_distance_evaluations_saved"] / total if total else None
            ),
        }

    all_cases = aggregate([pair for values in cells.values() for pair in values])
    child_rows = [r for r in rows if r["family"] == "candidate:1"]
    quality = panel_quality(child_rows, max_loss)
    passed = quality["quality_pass"] and all_cases["incremental_distance_evaluations_saved"] > 0
    if max_loss is None:
        passed = (
            passed
            and all(preserves_quality(r) for r in rows)
            and all_cases["lost_safe_stops"] == 0
            and all_cases["gained_safe_stops"] > 0
        )
    return {
        "advance_to_timing": passed,
        "extension_quality": quality,
        "all": all_cases,
        "by_filter": {str(t): aggregate(values) for t, values in cells.items()},
    }


def timing_comparison(result, condition, draws, seed):
    """Ratios use the same vector, filter, reader and block for both policies."""
    from .timing import _estimate

    rows = {
        (r["family"], r["handle"], r["block"]): r
        for r in result["samples"]
        if r["phase"] == "sample"
    }
    continuing = {
        r["handle"]
        for r in result["quality"]
        if r["filter"] == condition and r["family"] == "candidate:1" and not r["checkpoint"]
    }

    def ratio(child, parent, subset=None):
        selected = []
        for (arm, handle, block), row in rows.items():
            if arm == child and (subset is None or handle in subset):
                baseline = rows[parent, handle, block]
                if baseline["reader"] != row["reader"]:
                    raise ValueError("paired timing readers differ")
                selected.append({**row, "native_ns": baseline["request_ns"]})
        return {
            "sample_pairs": len(selected),
            "mean_incremental_ns": (
                sum(r["request_ns"] - r["native_ns"] for r in selected) / len(selected)
                if selected
                else None
            ),
            **_estimate(selected, draws, seed),
        }

    target = {r["handle"] for r in result["quality"] if r["filter"] == condition}
    return {
        "controls_pass": result["timing"]["controls_pass"],
        "extension_over_incumbent": ratio("candidate:1", "candidate:0"),
        "forced_continuation_extension_over_incumbent_on_target": ratio(
            "matched:1", "matched:0", target
        ),
        "forced_continuation_extension_over_incumbent_on_actual_target_continuations": ratio(
            "matched:1", "matched:0", continuing
        ),
    }


def extend_same_run(controller, cid, condition, resources):
    from .core import write
    from .search import quality_ok

    candidate = controller.state["candidates"][cid]
    receipt = candidate.get("intermediate", {})
    if (
        receipt.get("run_id") != controller.run_id
        or receipt.get("payload_sha256")
        != digest({"kind": "intermediate", "handles": [], "policies": [candidate["policy"]]})
        or not quality_ok(receipt, "candidate:0", controller.max_loss)
        or not any(r["checkpoint"] for r in receipt["quality"])
        or not inactive(candidate["policy"], condition)
    ):
        raise ValueError(
            "choose a same-run incumbent with passing intermediate quality, safe stops "
            "and an inactive target"
        )
    nfit, ncompare = 64, 16
    excluded = (
        set(controller.state["measured_groups"])
        | controller.intermediate_groups
        | controller.repair_groups
    )
    panels = choose_panels(
        controller.development.values(),
        excluded,
        controller.comparison["seed"],
        condition,
        nfit,
        ncompare,
    )
    n = len(panels["compare"])
    # Cold acquisition and paired quality, then one cached intermediate check and
    # a two-block full confirmation. The worker separately reserves pending repairs.
    reserve = resources["minimum_confirmation_queries"] + 2 * len(
        controller.intermediate_groups
    ) * len(FILTERS)
    if controller.breadth:
        pending = max(0, 2 - len(controller.state["revisions"]))
        reserve += pending * ((controller.limits.query_cap - controller.limits.final_reserve) // 20)
    if resources["discovery_queries_remaining"] < reserve + (3 + len(POINTS)) * nfit + 6 * n:
        raise ValueError("extension would spend the remaining finalist reservation")
    result = controller.remote(acquisition(panels["fit"]))
    child, selection = learn(
        candidate["policy"], condition, result, panels["fit"], controller.max_loss
    )
    directory = controller.root / "agent/evidence" / result["request_id"]
    write(directory / "extension-fit.json", selection)
    if child is None:
        return {
            "incumbent_id": cid,
            "fit_request": result["request_id"],
            "status": selection["reason"],
        }
    path = "policies/extension-" + result["request_id"] + ".json"
    write(controller.root / "agent" / path, child)
    answer = controller.screen([path], panels["compare"], None, parent_id=cid)
    child_id = answer["candidate_ids"][0]
    saved = controller.state["candidates"][child_id]
    quality = paired_quality(
        saved["screen_result"]["quality"], panels["compare"], condition, controller.max_loss
    )
    saved["extension"] = {
        "incumbent_id": cid,
        "fit_request": result["request_id"],
        "target": condition,
        "paired_quality": quality,
    }
    return {"candidate_id": child_id, **saved["extension"]}
