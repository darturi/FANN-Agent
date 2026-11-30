"""Offline inspection and allocation entrypoint for an external-incumbent development experiment."""

import argparse
import json
import os
import subprocess
import time
import uuid
from pathlib import Path

from .core import FILTERS, MIXED_TIMING, digest, read, verify_initial, write
from .deploy import ContainerExecutor, verify_package, verify_running_code
from .engine import Engine
from .extension import acquisition, inactive, learn, paired_quality, screen, timing_comparison
from .transport import require_authorization


def inspect(root):
    """Compute a cold-cache upper bound for every phase without creating a ledger."""
    plan = read(root / "private/extension-plan.json")
    config = read(root / "config.json")
    design = config["comparison"]
    if not design.get("development_only") or design["timing_design"] != MIXED_TIMING:
        raise ValueError("expected a dedicated interleaved development stage")
    parent = plan["incumbent"]
    if digest(parent) != plan["incumbent_sha256"] or not inactive(parent, plan["filter"]):
        raise ValueError("incumbent binding or target filter invalid")
    engine = Engine(root, None, preview=True)
    fit_handles, compare = plan["panels"]["fit"], plan["panels"]["compare"]
    fit_cases, fit_bound = engine.request_bound(acquisition(fit_handles))
    quality_cases, quality_bound = engine.request_bound(screen(parent, parent, compare))
    _, timing_bound = engine.request_bound(screen(parent, parent, compare, plan["blocks"]))
    groups = {r["group"] for r in quality_cases}
    if (
        {r["group"] for r in fit_cases} & groups
        or any(r["filter"] != plan["filter"] for r in fit_cases)
        or len(quality_cases) != len(groups) * len(FILTERS)
        or len(fit_cases) != design["initial_groups"]
        or len(groups) != design["screen_groups"]
    ):
        raise ValueError("fit and paired comparison require disjoint complete vector groups")
    limits = config["limits"]
    discovery = limits["query_cap"] - limits["final_reserve"]
    total = fit_bound + quality_bound + timing_bound
    if total > discovery:
        raise ValueError("insufficient discovery budget to reserve the finalist timing panel")
    return {
        "run_id": config["run_id"],
        "fit_groups": len(fit_cases),
        "comparison_groups": len(groups),
        "comparison_cases": len(compare),
        "timing_blocks": plan["blocks"],
        "cold_query_bounds": {
            "acquisition": fit_bound,
            "paired_quality": quality_bound,
            "finalist_timing": timing_bound,
            "total": total,
        },
        "discovery_cap": discovery,
        "heldout_queries": 0,
    }


def analyze(root, phase, result):
    plan = read(root / "private/extension-plan.json")
    if phase == "selection":
        return learn(plan["incumbent"], plan["filter"], result, plan["panels"]["fit"])
    if phase != "timing":
        raise ValueError("unknown branch analysis")
    draws = read(root / "config.json")["limits"]["bootstrap_draws"]
    return timing_comparison(result, plan["filter"], draws, int(result["request_id"][:8], 16))


def runtime_analysis(root, phase, result):
    # Torch's login interpreter has no guaranteed NumPy. Fit and resample using
    # the same pinned runtime that just produced the bound response.
    output = subprocess.run(
        [
            "/share/apps/apptainer/bin/apptainer",
            "exec",
            "--cleanenv",
            "--containall",
            "--no-home",
            "--bind",
            f"{root}:/stage:ro",
            "--env",
            "PYTHONPATH=/stage/code/experiments/torch-clean-start-v4:/opt/torch-reviews/vendor",
            "--env",
            "PYTHONDONTWRITEBYTECODE=1",
            "--env",
            "OPENBLAS_NUM_THREADS=1",
            read(root / "deployment.json")["image"],
            "python",
            "-B",
            "-m",
            "fannclean.branch",
            "analyze",
            "--root",
            "/stage",
            "--phase",
            phase,
            "--request-id",
            result["request_id"],
        ],
        check=True,
        stdout=subprocess.PIPE,
        timeout=600,
    )
    return json.loads(output.stdout)


def phase_runner(directory, budget, deadline, execute, receipts, clock=time.monotonic):
    def action(phase, payload):
        identity = uuid.uuid4().hex
        write(directory / (phase + "-request.json"), {"request_id": identity, "payload": payload})
        remaining = int(deadline - clock())
        if remaining < 1:
            raise TimeoutError("development experiment time expired")
        result = execute(identity, payload, timeout=remaining)
        if (
            result["run_id"] != budget["run_id"]
            or result["request_id"] != identity
            or result["status"] != "complete"
            or result["payload_sha256"] != digest(payload)
            or not result["private_cleanup_verified"]
        ):
            raise ValueError("native response binding or cleanup failed")
        used = result["ledger"]["requests"][identity]
        if (
            used["status"] != "settled"
            or not 0 < used["actual"] <= used["reserved"] <= budget["cold_query_bounds"][phase]
        ):
            raise ValueError("request exceeded predeclared phase reservation")
        receipts[phase] = {"request_id": identity, "queries": used["actual"]}
        return result

    return action


def run(root, execute, *, clock=time.monotonic, analysis=analyze):
    budget = inspect(root)
    plan = read(root / "private/extension-plan.json")
    config = read(root / "config.json")
    directory = root / "host/branch"
    directory.mkdir(parents=True, exist_ok=False)
    ledger = root / "private/query-ledger.json"
    if ledger.exists() and (read(ledger)["charged"] or read(ledger)["requests"]):
        raise ValueError("expected a fresh experiment ledger")
    deadline = clock() + config["limits"]["discovery_seconds"]
    write(directory / "budget.json", budget)
    receipts = {}

    action = phase_runner(directory, budget, deadline, execute, receipts, clock)

    parent, condition = plan["incumbent"], plan["filter"]
    fit_handles, compare = plan["panels"]["fit"], plan["panels"]["compare"]
    labels = action("acquisition", acquisition(fit_handles))
    child, selection = analysis(root, "selection", labels)
    write(directory / "selection.json", selection)
    verdict = {
        "status": "no_eligible_rule",
        "incumbent_sha256": digest(parent),
        "run_id": budget["run_id"],
        "requests": receipts,
        "heldout_queries": 0,
    }
    if child is not None:
        write(directory / "frozen-child.json", child)
        verdict["child_sha256"] = digest(child)
        paired = action("paired_quality", screen(parent, child, compare))
        quality = paired_quality(paired["quality"], compare, condition)
        verdict.update(status="failed_paired_quality_or_work", quality=quality)
        write(directory / "paired-quality.json", quality)
        if quality["advance_to_timing"]:
            timed = action("finalist_timing", screen(parent, child, compare, plan["blocks"]))
            repeated = paired_quality(timed["quality"], compare, condition)

            def outcomes(result):
                return {
                    (r["family"], r["handle"]): tuple(
                        r[k]
                        for k in (
                            "checkpoint",
                            "count",
                            "recall",
                            "fault",
                            "exhausted",
                            "policy_layer0_work",
                            "native_count",
                            "native_recall",
                            "native_layer0_work",
                        )
                    )
                    for r in result["quality"]
                }

            if repeated != quality or outcomes(timed) != outcomes(paired):
                raise ValueError("quality or work changed on the repeated comparison")
            timing = analysis(root, "timing", timed)
            verdict.update(timing=timing, status="development_timing_inconclusive")
            if timing["controls_pass"]:
                upper = timing["extension_over_incumbent"]["ci95"][1]
                verdict["status"] = (
                    "incremental_development_speedup"
                    if upper < 1
                    else "incremental_development_speedup_unresolved"
                )
            verdict["native_and_matched_timing"] = timed["timing"]
    write(directory / "verdict.json", verdict)
    return verdict


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["inspect", "run", "analyze"])
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--phase", choices=["selection", "timing"])
    parser.add_argument("--request-id", type=uuid.UUID)
    args = parser.parse_args()
    root = args.root.resolve()
    if args.action == "analyze":
        result = read(root / "private/requests" / args.request_id.hex / "response.json")
        print(json.dumps(analyze(root, args.phase, result)))
        return
    verify_package(root)
    verify_running_code(root)
    verify_initial(root)
    if args.action == "inspect":
        answer = inspect(root)
    else:
        require_authorization(root)
        if not os.environ.get("SLURM_JOB_ID"):
            raise ValueError("run inside the allocated Torch job")
        answer = run(root, ContainerExecutor(root), analysis=runtime_analysis)
    print(json.dumps(answer))


if __name__ == "__main__":
    main()
