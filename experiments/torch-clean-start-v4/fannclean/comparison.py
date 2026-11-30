"""Paired clean-start development benchmark with a scripted baseline."""

import re
import uuid
from collections import defaultdict
from pathlib import Path

from fannagent.api.broad_policy import FEATURES

from .core import MIXED_TIMING, digest, read, write
from .search import qualified, quality_ok

DEFAULT_CHECKPOINTS = (1, 2, 4, 8, 16, 32, 64)
DEFAULT_FEATURES = ("qualifying_count", "frontier_distance", "frontier_gap")
REVISION_MODE = "agent_revision"
INDEPENDENT_MODE = "agent_from_scratch"
FIRST_SCREEN_CALL_LIMIT = 12


def target_free_discovery(plan):
    return plan.get("mode") == INDEPENDENT_MODE and "latency_reduction_target" not in plan


def vector_id(vector):
    return digest([float(value) or 0.0 for value in vector])


def prepare_design(plan, cases):
    keys = {"arm", "seed", "initial_groups", "followup_groups", "screen_groups"}
    optional = {
        "mode",
        "intermediate_groups",
        "repair_groups",
        "breadth_first",
        "timing_design",
        "final_blocks",
        "development_only",
        "latency_reduction_target",
        "reference_policy_sha256",
        "freeze_on_development_target",
        "per_filter_timing_margin",
        "discovery_guidance",
        "optimizable_latency_share",
    }
    if not isinstance(plan, dict) or set(plan) - optional != keys:
        raise ValueError("comparison design requires arm, seed and three group counts")
    if "development_only" in plan and (
        plan["development_only"] is not True or plan["arm"] != "scripted"
    ):
        raise ValueError("development-only branch comparison requires its own scripted stage")
    if "timing_design" in plan and plan["timing_design"] != MIXED_TIMING:
        raise ValueError("unsupported comparison timing design")
    if "latency_reduction_target" in plan:
        target = plan["latency_reduction_target"]
        if type(target) not in (int, float) or not 0 < target < 1:
            raise ValueError("latency reduction target must be a fraction between zero and one")
    blocks = plan.get("final_blocks", 2)
    if type(blocks) is not int or not 2 <= blocks <= 6:
        raise ValueError("predeclare two to six final blocks")
    if "breadth_first" in plan and (
        plan["breadth_first"] is not True or plan.get("mode") != REVISION_MODE
    ):
        raise ValueError("breadth-first screening requires agent revision mode")
    mode = plan.get("mode")
    independent = mode == INDEPENDENT_MODE
    target_free = target_free_discovery(plan)
    if "optimizable_latency_share" in plan:
        share = plan["optimizable_latency_share"]
        if not independent or type(share) not in (int, float) or not 0 < share <= 1:
            raise ValueError(
                "optimizable latency share must be in (0, 1] for independent discovery"
            )
    if "discovery_guidance" in plan and (plan["discovery_guidance"] is not True or not independent):
        raise ValueError("discovery guidance applies to independent discovery")
    if "freeze_on_development_target" in plan and (
        plan["freeze_on_development_target"] is not True or not independent or target_free
    ):
        raise ValueError("target-based freezing requires independent discovery")
    if "per_filter_timing_margin" in plan:
        margin = plan["per_filter_timing_margin"]
        if (
            not (plan.get("freeze_on_development_target") or target_free)
            or type(margin) not in (int, float)
            or not 0 < margin < 1
        ):
            raise ValueError("a per-filter timing margin requires a development freeze design")
    if independent:
        if plan.get("timing_design") != MIXED_TIMING:
            raise ValueError("independent discovery requires interleaved timing")
        if plan["initial_groups"] != 0:
            raise ValueError("independent discovery requires zero initial groups")
        if (not target_free or "reference_policy_sha256" in plan) and not re.fullmatch(
            r"[0-9a-f]{64}", str(plan.get("reference_policy_sha256", ""))
        ):
            raise ValueError(
                "independent discovery requires a valid frozen reference hash "
                "when specified or using a target"
            )
    elif "reference_policy_sha256" in plan:
        raise ValueError("fixed post-freeze reference requires independent discovery")
    if {"intermediate_groups", "repair_groups"} & plan.keys() and mode not in (
        REVISION_MODE,
        INDEPENDENT_MODE,
    ):
        raise ValueError("intermediate and repair panels require agent revision mode")
    if plan["arm"] not in ("scripted", "agent") or type(plan["seed"]) is not int:
        raise ValueError("comparison arm must be scripted or agent, with an integer seed")
    if "mode" in plan and (
        mode not in (REVISION_MODE, INDEPENDENT_MODE)
        or plan["arm"] != "agent"
        or plan["followup_groups"] != 0
    ):
        raise ValueError("agent revision requires the agent arm and no scripted follow-up sample")
    for name in ("initial_groups", "followup_groups", "screen_groups"):
        minimum = (
            0 if name == "followup_groups" or (independent and name == "initial_groups") else 2
        )
        if type(plan[name]) is not int or plan[name] < minimum:
            raise ValueError("invalid comparison group count: " + name)
    if plan["screen_groups"] > 73:
        raise ValueError("the native screen admits at most 73 complete seven-condition groups")
    roles = {}
    vectors = {}
    for case in cases:
        group, role = case["group"], case["role"]
        if group in roles:
            continue
        identity = vector_id(case["vector"])
        if identity in vectors and vectors[identity] != group:
            raise ValueError("identical vectors must belong to one group")
        vectors[identity] = group
        roles[group] = (role, identity)
    ndev = sum(role == "development" for role, _ in roles.values())
    if plan["initial_groups"] + plan["followup_groups"] + plan["screen_groups"] > ndev:
        raise ValueError("comparison sample sizes exceed the development groups")
    if mode in (REVISION_MODE, INDEPENDENT_MODE):
        available = ndev - plan["initial_groups"] - plan["screen_groups"]
        repair = plan.get("repair_groups", min(3 * plan["screen_groups"], available // 2))
        if type(repair) is not int or not 1 <= repair < available:
            raise ValueError(
                "reserve development vectors for both repairs and intermediate confirmation"
            )
        intermediate = plan.get("intermediate_groups", min(128, available - repair))
        if type(intermediate) is not int or not 1 <= intermediate <= available - repair:
            raise ValueError("intermediate and repair panels must fit disjoint development groups")
        plan = {**plan, "intermediate_groups": intermediate, "repair_groups": repair}
    if sum(role == "test" for role, _ in roles.values()) < 2:
        raise ValueError("the experiment requires a protected test panel")
    if independent:
        return {**plan, "cohort_sha256": digest(roles)}
    return {
        **plan,
        "cohort_sha256": digest(roles),
        "bootstrap_checkpoints": [8, 16, 32, 64, 96, 128, 192, 256]
        if plan.get("breadth_first")
        else list(DEFAULT_CHECKPOINTS),
        "bootstrap_features": list(FEATURES)
        if plan.get("breadth_first")
        else list(DEFAULT_FEATURES),
    }


def panel_groups(queries, plan):
    grouped = defaultdict(list)
    for query in queries:
        grouped[query["group"]].append(query["handle"])
    ordered = sorted(grouped, key=lambda key: digest([plan["seed"], "panel", key]))
    initial = plan["initial_groups"]
    followup = initial + plan["followup_groups"]
    mid = followup + plan.get("intermediate_groups", 0)
    repair = mid + plan.get("repair_groups", 0)
    return grouped, {
        "initial": ordered[:initial],
        "followup": ordered[initial:followup],
        "screen": ordered[-plan["screen_groups"] :],
        "intermediate": ordered[followup:mid],
        "repair": ordered[mid:repair],
    }


def panels(root, plan):
    grouped, groups = panel_groups(read(Path(root) / "agent/task.json")["queries"], plan)
    return [
        [h for group in groups[name] for h in sorted(grouped[group])]
        for name in ("initial", "followup", "screen")
    ]


def batches(handles):
    # The native acquisition tool admits at most 512 cases, or 73 whole vector groups.
    for i in range(0, len(handles), 511):
        yield handles[i : i + 511]


def dispatch(controller, name, /, **args):
    controller.client.call("heartbeat")
    answer = controller.call(uuid.uuid4().hex, name, args)
    if "error" in answer or answer.get("fit_failed"):
        raise ValueError(f"{name}: {answer.get('error', answer.get('output'))}")
    controller.client.call("heartbeat")
    return answer


def acquire(controller, handles, plan):
    for subset in batches(handles):
        dispatch(
            controller,
            "acquire",
            handles=subset,
            checkpoints=plan["bootstrap_checkpoints"],
            features=plan["bootstrap_features"],
        )


def bootstrap(controller, plan):
    initial, _, screen = panels(controller.root, plan)
    dispatch(
        controller,
        "plan_search",
        plan="Collect the common clean-start panel across all filters. "
        "Fit candidates on fresh observations, screen on unused vector groups, "
        "and reserve enough queries to confirm the stage's quality and latency objectives.",
    )
    acquire(controller, initial, plan)
    return {
        "initial_handles_sha256": digest(initial),
        "screen_handles": screen,
        "initial_groups": plan["initial_groups"],
    }


def run_scripted(root, client):
    from .controller import Controller, empty_policy

    root = Path(root)
    plan = read(root / "config.json").get("comparison")
    if plan and plan.get("development_only"):
        raise ValueError("use the sealed development-only branch runner for this stage")
    if not plan or plan["arm"] != "scripted":
        raise ValueError("scripted runner requires its own sealed comparison arm")
    worker = client.status()
    if (
        worker.get("status") != "running"
        or worker.get("run_id") != read(root / "config.json")["run_id"]
    ):
        raise ValueError("scripted runner requires its matching fresh worker")
    controller = Controller(root, client)
    start = bootstrap(controller, plan)
    _, followup, screen = panels(root, plan)
    acquire(controller, followup, plan)
    portfolio = dispatch(
        controller,
        "fit_batch",
        name="scripted",
        checkpoints=plan["bootstrap_checkpoints"],
        features=plan["bootstrap_features"],
    )["candidates"]
    eligible_portfolio = [
        r
        for r in portfolio
        if r["all"]["stops"] and not (r["all"]["recall_losses"] or r["all"]["count_losses"])
    ]
    learned = next((r for r in eligible_portfolio if not r["name"].startswith("fixed-")), None)
    shortlist = eligible_portfolio[:4]
    if learned and learned not in shortlist:
        shortlist = [*shortlist[:3], learned]
    candidate_id = None
    reason = "No portfolio candidate passed first-stop replay and controlled native screening."
    if shortlist:
        screened = dispatch(
            controller,
            "evaluate",
            policy_paths=[r["policy_path"] for r in shortlist],
            handles=screen,
        )
        eligible = []
        for i, identity in enumerate(screened["candidate_ids"]):
            family = f"candidate:{i}"
            result = controller.state["candidates"][identity]["screen_result"]
            if quality_ok(result, family) and result["timing"]["controls_pass"]:
                estimate = result["timing"]["families"][family]
                for_native = estimate["all"].get("ci95", [0, 2])[1]
                for_matched = estimate["matched"].get("ci95", [0, 2])[1]
                if max(for_native, for_matched) < 1:
                    eligible.append((for_native, identity))
        if eligible:
            _, nominee = min(eligible)
            dispatch(controller, "confirm", candidate_id=nominee)
            if qualified(controller.state["candidates"][nominee]["confirmation"], "candidate:0"):
                candidate_id = nominee
                reason = "The best eligible screen passed full strict native confirmation."
            else:
                reason = "The selected screen failed full strict native confirmation."

    policy = (
        controller.state["candidates"][candidate_id]["policy"] if candidate_id else empty_policy()
    )
    disposition = {
        "status": "policy_frozen" if candidate_id else "abstained",
        "candidate_id": candidate_id,
        "reason": reason,
    }
    controller.state["terminal"] = disposition
    write(controller.path, controller.state)
    freeze = {
        "run_id": controller.run_id,
        "policy": policy,
        "disposition": disposition,
        "test_feedback_seen": False,
    }
    write(root / "host/freeze.json", freeze)
    result = {
        "run_id": controller.run_id,
        "status": disposition["status"],
        "model_closed": True,
        "freeze_sha256": digest(freeze),
        "model_charged_usd": "0",
        **start,
    }
    write(root / "host/model-closed.json", result)
    return result


def check_portfolio(checkpoints, features):
    if not 1 <= len(checkpoints) <= 12 or checkpoints != sorted(set(checkpoints)):
        raise ValueError("supply up to twelve sorted distinct checkpoints")
    if (
        any(not 1 <= c <= 4096 for c in checkpoints)
        or not features
        or not set(features) <= set(FEATURES)
    ):
        raise ValueError("choose legal checkpoints and causal features")


def compare_reports(reports):
    by_seed = defaultdict(dict)
    used = set()
    cohort = None
    for result in reports:
        metadata = result["comparison"]
        seed, arm = metadata["seed"], metadata["arm"]
        if cohort is None:
            cohort = metadata["cohort_sha256"]
        if cohort != metadata["cohort_sha256"]:
            raise ValueError("all seeds must use the same static queries and split")
        if (
            arm not in ("scripted", "agent")
            or arm in by_seed[seed]
            or result["run_id"] in used
            or not metadata["initial_handles_sha256"]
            or result.get("test_feedback_returned_to_agent") is not False
            or result["accounting"]["unsettled_requests"]
        ):
            raise ValueError("comparison requires distinct settled runs and a shared initial panel")
        by_seed[seed][arm] = result
        used.add(result["run_id"])
    seeds = []
    for seed, arms in sorted(by_seed.items()):
        if set(arms) != {"scripted", "agent"}:
            raise ValueError(f"seed {seed} requires both finalized arms")
        excluded = {"arm", "model_calls", "model_charged_usd"}
        identities = [
            {k: v for k, v in result["comparison"].items() if k not in excluded}
            for result in arms.values()
        ]
        if identities[0] != identities[1]:
            raise ValueError(
                f"seed {seed} arms differ in dataset, software, initial panel or limits"
            )
        outcome = {}
        for arm, result in arms.items():
            metadata = result["comparison"]
            held_out = result["cohorts"]["held_out"]
            timing = held_out["timing"]
            outcome[arm] = {
                "run_id": result["run_id"],
                "status": result["agent_disposition"]["status"],
                "quality": held_out["quality"]["candidate:0"],
                "controls_pass": timing["controls_pass"],
                "timing": timing["families"]["candidate:0"]["all"],
                "qualified": held_out["qualified_agent_win"],
                "discovery_queries": result["accounting"]["discovery_queries"],
                "model_calls": metadata["model_calls"],
                "model_charged_usd": metadata["model_charged_usd"],
            }
        seeds.append({"seed": seed, **outcome})
    return {
        "schema": "fannagent.paired-clean-start.v1",
        "pair_count": len(seeds),
        "qualified_runs": {
            arm: sum(p[arm]["qualified"] for p in seeds) for arm in ("scripted", "agent")
        },
        "pairs": seeds,
    }
