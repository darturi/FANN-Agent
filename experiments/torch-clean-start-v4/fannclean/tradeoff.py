"""Development-only search for a recall/latency operating point on the Reviews workload."""

import argparse
import json
import os
import random
import time
from collections import defaultdict
from pathlib import Path

from fannagent.api.broad_policy import validate

from .branch import phase_runner
from .core import FILTERS, MIXED_TIMING, digest, read, verify_initial, write
from .deploy import ContainerExecutor, verify_package, verify_running_code
from .engine import Engine, empty
from .extension import predicate, screen
from .transport import require_authorization

POINTS = [8, 16, 24, 32, 48, 64, 96, 128, 160, 192]
FEATURES = ["qualifying_count", "frontier_gap", "layer0_distance_evaluations"]
SCHEDULES = [
    *((cp,) for cp in POINTS),
    (8, 16, 32, 64, 96, 128),
    (16, 32, 64, 96, 128),
    (24, 48, 96, 160),
    (32, 64, 96, 128),
    (8, 32, 96),
    (16, 48, 96),
    (32, 96),
    (64, 128),
]
GAPS = [None, -0.05, -0.025, -0.01, 0, 0.01, 0.025, 0.05, 0.075, 0.10, 0.125, 0.15]


def acquire(handles, points=POINTS):
    return {"kind": "acquire", "handles": handles, "checkpoints": points, "features": FEATURES}


def inspect(root):
    config = read(root / "config.json")
    design = config["comparison"]
    plan = read(root / "private/tradeoff-plan.json")
    p = plan["panels"]
    if not design.get("development_only") or design["timing_design"] != MIXED_TIMING:
        raise ValueError("tradeoff search requires an interleaved development stage")
    if not (
        0 < plan["fit_loss_budget"] <= plan["relative_loss_budget"] < 1
        and 0 < plan["latency_reduction_target"] < 1
    ):
        raise ValueError("invalid recall or latency objective")
    engine = Engine(root, None, preview=True)
    groups = {}
    bounds = {}
    for phase in ("fit", "extra", "hard", "challenge"):
        payload = acquire(p[phase], [64, 96, 128, 160, 192] if phase == "challenge" else POINTS)
        cases, bounds[phase] = engine.request_bound(payload)
        groups[phase] = {c["group"] for c in cases}
        if phase == "fit":
            if (
                len(cases) != len(FILTERS) * len(groups[phase])
                or len(groups[phase]) != design["initial_groups"]
            ):
                raise ValueError("incomplete all-filter fit panel")
        elif any(c["filter"] != -1 for c in cases):
            raise ValueError("unfiltered acquisition required")
    if sum(map(len, groups.values())) != len(set.union(*groups.values())):
        raise ValueError("fit, hard-example and comparison groups must be disjoint")
    parent = validate(plan["incumbent"])
    for phase, blocks in (("quality", None), ("timing", plan["blocks"])):
        cases, bounds[phase] = engine.request_bound(screen(parent, parent, p["compare"], blocks))
    if (
        {c["group"] for c in cases} != groups["challenge"]
        or len(cases) != len(groups["challenge"]) * len(FILTERS)
        or len(groups["challenge"]) != design["screen_groups"]
    ):
        raise ValueError("incomplete paired comparison")
    total = sum(bounds.values())
    cap = config["limits"]["query_cap"] - config["limits"]["final_reserve"]
    if total > cap:
        raise ValueError("predeclared experiment exceeds development budget")
    return {
        "run_id": config["run_id"],
        "cold_query_bounds": {**bounds, "total": total},
        "discovery_cap": cap,
    }


def trajectories(result, handles, points=POINTS):
    if result["payload_sha256"] != digest(acquire(handles, points)):
        raise ValueError("unexpected evidence binding")
    diagnostics = {r["handle"]: r for r in result["acquisition_diagnostics"]}
    if set(diagnostics) != set(handles) or len(diagnostics) != len(handles):
        raise ValueError("incomplete acquisition diagnostics")
    by_handle = {h: {} for h in handles}
    for r in result["evidence"]:
        frames = by_handle[r["handle"]]
        cp = r["checkpoint"]
        if (
            cp in frames
            or cp not in points
            or r["kind"] != "acquisition"
            or r["run_id"] != result["run_id"]
            or r["request_id"] != result["request_id"]
            or r["observation_schedule"] != points
            or r["fault"]
            or r["exhausted"]
            or r["native_layer0_work"] < r["features"]["layer0_distance_evaluations"]
        ):
            raise ValueError("invalid forced-prefix observation")
        frames[cp] = r
    for handle, frames in by_handle.items():
        diag = diagnostics[handle]
        if (
            diag["fault"]
            or diag["exhausted"]
            or len(frames) != diag["reached_frames"]
            or sorted(frames) != points[: len(frames)]
        ):
            raise ValueError("missing prefix or failed capture")
    return by_handle


def stopping_row(frames, schedule, gap):
    for cp in schedule:
        r = frames.get(cp)
        if r is None:
            break
        f = r["features"]
        if (f["qualifying_count"] or 0) >= 10 and (
            gap is None or (f["frontier_gap"] is not None and f["frontier_gap"] >= gap)
        ):
            return r
    return None


def evaluate_rule(cases, schedule, gap):
    total = loss = saved = stopped = count_losses = 0
    for frames in cases:
        total += next(iter(frames.values()))["native_recall"]
        r = stopping_row(frames, schedule, gap)
        if r is not None:
            stopped += 1
            loss += max(0, r["native_recall"] - r["label"]["recall"])
            saved += r["native_layer0_work"] - r["features"]["layer0_distance_evaluations"]
            count_losses += not r["label"]["count_preserving"]
    return {
        "relative_loss": loss / total if total else 0,
        "saved": saved,
        "stopped": stopped,
        "count_losses": count_losses,
    }


def learn(plan, acquisitions):
    panels = plan["panels"]
    by_filter = defaultdict(list)
    hard = []
    missing = []
    for phase in ("fit", "extra", "hard"):
        for handle, frames in trajectories(acquisitions[phase], panels[phase]).items():
            if not frames:
                missing.append(handle)
                continue
            t = next(iter(frames.values()))["filter"]
            (hard if phase == "hard" else by_filter[t]).append(frames)
    policy = {
        **empty(),
        "name": "recall-budget-reviews",
        "rationale": "Per-filter first-stop rules fitted to recall loss and search work.",
    }
    fitted = {}
    for t in FILTERS:
        cases = by_filter[t]
        if not cases:
            raise ValueError("no representative labels for filter")
        candidates = []
        for schedule in [(), *SCHEDULES]:
            for gap in GAPS if schedule else [None]:
                rep = evaluate_rule(cases, schedule, gap)
                difficult = evaluate_rule(hard, schedule, gap) if t == -1 and hard else None
                risk = (
                    0.9 * rep["relative_loss"] + 0.1 * difficult["relative_loss"]
                    if difficult
                    else rep["relative_loss"]
                )
                if (
                    rep["relative_loss"] <= plan["fit_loss_budget"]
                    and risk <= plan["fit_loss_budget"]
                    and not rep["count_losses"]
                    and not (difficult and difficult["count_losses"])
                ):
                    rank = (rep["saved"], -risk, -len(schedule), gap is None)
                    candidates.append((rank, schedule, gap, rep, difficult))
        _, points, gap, rep, difficult = max(candidates, key=lambda x: x[0])
        root = ["ge", ["feature", "qualifying_count"], 10]
        if gap is not None:
            root = ["and", root, ["ge", ["feature", "frontier_gap"], gap]]
        policy["programs"][predicate(t)] = {
            "root": root if points else False,
            "checkpoints": list(points),
            "updates": {},
        }
        fitted[str(t)] = {
            "points": list(points),
            "gap": gap,
            "representative": rep,
            "hard": difficult,
        }
    return validate(policy), {"rules": fitted, "unreached_first_checkpoint": missing}


def quality_summary(rows):
    nr = sum(r["native_recall"] for r in rows)
    pr = sum(r["recall"] for r in rows)
    work = sum(r["native_layer0_work"] for r in rows)
    return {
        "cases": len(rows),
        "native_recall": nr / len(rows),
        "policy_recall": pr / len(rows),
        "relative_loss": (nr - pr) / nr if nr else None,
        "absolute_loss": (nr - pr) / len(rows),
        "loss_cases": sum(r["native_recall"] > r["recall"] for r in rows),
        "worst_absolute_loss": max(r["native_recall"] - r["recall"] for r in rows),
        "count_losses": sum(r["count"] < r["native_count"] for r in rows),
        "faults": sum(bool(r["fault"] or r["exhausted"]) for r in rows),
        "stops": sum(bool(r["checkpoint"]) for r in rows),
        "work_reduction": 1 - sum(r["policy_layer0_work"] for r in rows) / work if work else None,
    }


def compare_quality(result, handles):
    out = {}
    for family in ("candidate:0", "candidate:1"):
        rows = [r for r in result["quality"] if r["family"] == family]
        if (
            set(r["handle"] for r in rows) != set(handles)
            or len(rows) != len(handles)
            or any(r["role"] != "development" for r in rows)
        ):
            raise ValueError("incomplete development quality response")
        groups = defaultdict(list)
        for r in rows:
            groups[r["group"]].append(r)
        if any({r["filter"] for r in group} != set(FILTERS) for group in groups.values()):
            raise ValueError("incomplete group")
        summary = quality_summary(rows)
        cells = [
            (sum(r["native_recall"] for r in groups[g]), sum(r["recall"] for r in groups[g]))
            for g in sorted(groups)
        ]
        rng = random.Random(1124)
        draws = []
        for _ in range(10000):
            sampled = rng.choices(cells, k=len(cells))
            base = sum(a for a, b in sampled)
            if base:
                draws.append(1 - sum(b for a, b in sampled) / base)
        draws.sort()
        summary["relative_loss_ci95"] = (
            [draws[int(q * (len(draws) - 1))] for q in (0.025, 0.975)] if draws else None
        )
        out[family] = {
            "all": summary,
            "by_filter": {
                str(t): quality_summary([r for r in rows if r["filter"] == t]) for t in FILTERS
            },
        }
    return out


def challenge_summary(result, handles, quality):
    frames = trajectories(result, handles, [64, 96, 128, 160, 192])
    policy = {r["handle"]: r for r in quality["quality"] if r["family"] == "candidate:1"}
    summary = {}
    for cp in (64, 96, 128, 160, 192):
        at = [table[cp] for table in frames.values() if cp in table]
        hard = [r for r in at if r["native_recall"] > r["label"]["recall"]]
        outcomes = [policy[r["handle"]] for r in hard]
        summary[str(cp)] = {
            "reached": len(at),
            "unsafe_prefixes": len(hard),
            "continued_past_checkpoint": sum(
                not r["checkpoint"] or r["checkpoint"] > cp for r in outcomes
            ),
            "retained_native_recall": sum(r["recall"] >= r["native_recall"] for r in outcomes),
        }
    return summary


def judge(plan, quality, timing):
    s = quality["candidate:1"]["all"]
    if s["count_losses"] or s["faults"]:
        return "quality_integrity_failure"
    if not timing["controls_pass"]:
        return "timing_inconclusive"
    tm = timing["families"]["candidate:1"]["all"]
    cap, target = plan["relative_loss_budget"], 1 - plan["latency_reduction_target"]
    if s["relative_loss"] is None or s["relative_loss"] > cap or tm["ratio"] > target:
        return "target_missed_on_development_panel"
    if s["relative_loss_ci95"][1] <= cap and tm["ci95"][1] <= target:
        return "development_target_supported"
    return "development_point_target_met_intervals_cross_boundary"


def run(root, execute):
    budget = inspect(root)
    plan = read(root / "private/tradeoff-plan.json")
    panels = plan["panels"]
    folder = root / "host/tradeoff"
    folder.mkdir(parents=True, exist_ok=False)
    ledger = root / "private/query-ledger.json"
    if ledger.exists() and read(ledger)["requests"]:
        raise ValueError("expected a fresh ledger")
    receipts = {}
    action = phase_runner(
        folder,
        budget,
        time.monotonic() + read(root / "config.json")["limits"]["discovery_seconds"],
        execute,
        receipts,
    )
    write(folder / "budget.json", budget)
    acquisitions = {
        phase: action(phase, acquire(panels[phase])) for phase in ("fit", "extra", "hard")
    }
    child, fit = learn(plan, acquisitions)
    write(folder / "fit.json", fit)
    write(folder / "frozen-policy.json", child)
    parent = plan["incumbent"]
    handles = panels["compare"]
    quality = action("quality", screen(parent, child, handles))
    summary = compare_quality(quality, handles)
    write(folder / "quality-summary.json", summary)
    probe = action("challenge", acquire(panels["challenge"], [64, 96, 128, 160, 192]))
    answer = {
        "run_id": budget["run_id"],
        "child_sha256": digest(child),
        "quality": summary,
        "late_loss_transfer": challenge_summary(probe, panels["challenge"], quality),
        "requests": receipts,
        "heldout_queries": 0,
        "status": "quality_integrity_failure",
    }
    if all(not s["all"]["faults"] and not s["all"]["count_losses"] for s in summary.values()):
        timed = action("timing", screen(parent, child, handles, plan["blocks"]))
        fields = (
            "handle",
            "family",
            "checkpoint",
            "count",
            "native_count",
            "recall",
            "native_recall",
            "fault",
            "exhausted",
            "policy_layer0_work",
            "native_layer0_work",
        )
        if sorted(tuple(r[k] for k in fields) for r in quality["quality"]) != sorted(
            tuple(r[k] for k in fields) for r in timed["quality"]
        ):
            raise ValueError("work or quality changed during timing")
        answer.update(timing=timed["timing"], status=judge(plan, summary, timed["timing"]))
    write(folder / "verdict.json", answer)
    return answer


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["inspect", "run"])
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    root = args.root.resolve()
    verify_package(root)
    verify_running_code(root)
    verify_initial(root)
    if args.action == "inspect":
        print(json.dumps(inspect(root)))
    else:
        require_authorization(root)
        if not os.environ.get("SLURM_JOB_ID"):
            raise ValueError("run inside the allocated Torch job")
        print(json.dumps(run(root, ContainerExecutor(root))["status"]))


if __name__ == "__main__":
    main()
