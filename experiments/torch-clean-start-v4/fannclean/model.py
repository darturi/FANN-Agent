"""Fresh Opus conversation, context-sized reservations, no automatic paid retries."""

import http.client
import json
import math
import os
import ssl
import time
import uuid
from decimal import Decimal
from pathlib import Path

import certifi

from .comparison import FIRST_SCREEN_CALL_LIMIT
from .controller import SYSTEM, Controller, empty_policy
from .core import Limits, canonical, digest, read, write
from .provider import verify_current_provider
from .transport import require_authorization

API_VERSION = "2026-10-21"
MODEL = "claude-opus-5-5"
INFERENCE = {
    "inference_geo": "global",
    "service_tier": "standard_only",
    "thinking": {"type": "adaptive"},
    "output_config": {"effort": "high"},
}
RATES = {
    "model": MODEL,
    "input_token_bound": 1000000,
    "input_usd_per_million": "4",
    "output_usd_per_million": "20",
}

INDEPENDENT_SYSTEM = f"""Design a deployable ANN stopping policy. You begin with an empty policy
directory and an empty observation log. Choose your own development measurements, features,
checkpoints and decision rules. Register your search plan with plan_search. Use list_queries
for acquisition handles. acquire returns measured prefix labels; truth itself stays private.
The full deployment language, limits, legal features and validator are in api/broad_contract.py.
Use scratch/ for offline Python/NumPy analysis and policies/ for your own programs. You may use
submit_policy for a complete policy, or write a policy with research_python and pass its path
to screen_quality. Omitting handles uses the common development screen. A first executable
policy must complete a native screen by the end of model call {FIRST_SCREEN_CALL_LIMIT}.
The deadline counts model responses, including errors, across context refreshes.
Use only runtime-available observations and measure the whole request latency. Respect the
declared checkpoint schedule when interpreting measurements. The held-out panel is private."""

CONTROLLED_CONFIRMATION = """
Full confirmation requires the intermediate quality check, zero result-count losses or
runtime faults, and passing interleaved timing controls against native and matched continuation.
Check remaining resources with inspect_state. Use finish to freeze a qualifying candidate
or to record an evidence-based abstention."""

STRUCTURE_FINISH = """ Normal finish requires two evaluation rounds,
two distinct nonempty program structures and coverage of all seven conditions. A reliable
improvement below the latency goal can be frozen and will be reported against that goal."""

TARGET_FINISH = """ Normal finish requires two evaluation rounds and all seven conditions.
Nominate your own finalist with finish once its full development confirmation
shows a latency-reduction point estimate at or above the target, with statistically resolved
improvement against native and matched continuation. The number of screened rule structures
is recorded separately. The controller freezes your qualifying nomination for one held-out test
after model closure. If you find no qualifying candidate, report abstention."""

DIAGNOSTIC_FINISH = """
Normal finish requires two evaluation rounds and evidence across all seven conditions.
Use confirm to measure full development quality and latency after intermediate qualification.
Nominate your finalist with finish if it reaches the latency target as a point estimate,
stays within the recall budget, preserves each result count, and avoids faults and fuel exhaustion.
The per-filter timing-control margin is {margin:.0%} in either direction. These intervals are
reported for inspection. The overall and order controls and statistically resolved improvements
against native and matched continuation determine eligibility for the held-out test.
If these timing qualification checks fail, finish still records your nominee and its policy.
Report abstention if you have no candidate that meets the development nomination criteria."""

TARGET_FREE_FINISH = """
Minimize measured end-to-end mean workload latency within the recall and result-count constraints.
Normal finish requires two completed evaluation rounds and evidence across all seven conditions.
Qualify a promising policy early with confirm, so a budget limit does not discard a usable result.
A full confirmation with passing controls and a positive gain resolved against both native and
matched continuation qualifies at any gain size. Compare qualified policies on the common
confirmation panel. The controller keeps the qualified policy with the strongest lower bound on
savings, breaking ties by measured gain. Check best_qualified_policy before choosing your next step.
Continue while you can name a plausible improvement and a test that could change your choice.
Prioritize experiments by expected additional net time saved for their cost and leave time and
queries to confirm a challenger. Finish with the best qualified policy when further experiments
are unlikely to improve it or would consume the confirmation reserve. Explain that judgment in
your stopping report. If no policy qualifies, report abstention and continue natively."""

DISCOVERY_GUIDANCE = """
Prefer short cycles of offline analysis and native testing. When a small development screen can
resolve a question about your policy, consider running it while the evidence is fresh. For a near
miss, consider testing a targeted revision based on the observed failures. Timing a promising
quality-passing candidate early can leave time to act on what the timing shows. Safe-stop coverage
helps prioritize candidates. Measured query latency is the evidence for a speedup.
Before extending offline analysis, consider the model and database budget you will need for
intermediate confirmation, full development timing, and your final nomination."""

DISCOVERY_REMINDER = (
    "The preceding context produced no completed development policy tests. "
    "Consider a small native screen for a plausible revision or advancing a promising candidate. "
    "Check that the remaining budget can cover confirmation and nomination.\n"
)


class Money:
    """Microdollars. Uncertain requests retain their entire reservation forever.

    Counting is an estimate, so an input margin is not a provider invoice guarantee.
    Any bound/rate/usage anomaly ends dispatch before its tools are executed.
    """

    def __init__(self, path, run_id, cap):
        self.path = Path(path)
        if self.path.exists():
            raise ValueError("fresh model ledger required; no conversation/ledger resume")
        self.state = {
            "run_id": run_id,
            "cap": int(Decimal(cap) * 1000000),
            "charged": 0,
            "calls": {},
            "closed": False,
        }
        self.save()

    def save(self):
        write(self.path, self.state)

    def status(self):
        remaining = self.state["cap"] - self.state["charged"]
        return {
            "model_remaining_usd": str(Decimal(remaining) / 1000000),
            "model_charged_usd": str(Decimal(self.state["charged"]) / 1000000),
            "model_exhausted": self.state["closed"] or remaining < 40960,
        }

    def reserve(self, identity, counted, output_limit, *, holdback=0):
        if self.state["closed"] or any(c["status"] == "open" for c in self.state["calls"].values()):
            raise ValueError("uncertain or closed model ledger")
        if type(counted) is not int or not 0 < counted <= 1000000:
            raise ValueError("invalid provider token estimate")
        envelope = counted + max(1024, math.ceil(counted * 0.10))
        if envelope > 1000000:
            raise ValueError("context envelope exceeds the reviewed model limit")
        remaining = self.state["cap"] - self.state["charged"]
        output = min(output_limit, (remaining - holdback - 4 * envelope) // 20)
        if output < 2048:
            raise ValueError("insufficient model budget for input plus reasoning/tool output")
        reserved = 4 * envelope + 20 * output
        self.state["calls"][identity] = {
            "status": "open",
            "count_estimate": counted,
            "input_envelope": envelope,
            "output_limit": output,
            "reserved": reserved,
        }
        self.state["charged"] += reserved
        self.save()
        return output

    def settle(self, identity, usage):
        c = self.state["calls"][identity]
        inputs, outputs = usage.get("input_tokens"), usage.get("output_tokens")
        if type(inputs) is not int or type(outputs) is not int or min(inputs, outputs) < 0:
            self.state["closed"] = True
            self.save()
            raise ValueError("missing provider usage; retain reservation, stop without retry")
        creation, hits = (
            usage.get("cache_creation_input_tokens", 0),
            usage.get("cache_read_input_tokens", 0),
        )
        if type(creation) is not int or type(hits) is not int or min(creation, hits) < 0:
            raise ValueError("unrecognized cache billing; retain reservation")
        actual = 4 * inputs + 20 * outputs + 8 * creation + 4 * hits
        supported = (
            not creation
            and not hits
            and inputs <= c["input_envelope"]
            and outputs <= c["output_limit"]
            and actual <= c["reserved"]
            and usage.get("service_tier", "standard") == "standard"
            and usage.get("inference_geo", "global") == "global"
            and usage.get("speed", "standard") == "standard"
        )
        c.update(
            status="settled" if supported else "billing_bound_violation", usage=usage, actual=actual
        )
        self.state["charged"] += (
            actual - c["reserved"] if supported else max(0, actual - c["reserved"])
        )
        self.state["closed"] = not supported
        self.save()
        if not supported:
            raise ValueError("provider billing envelope changed; stop before executing tools")


class Provider:
    def __init__(self):
        import minisweagent  # noqa: F401 -- existing local credential loader

        if any(os.environ.get(k) for k in ("ANTHROPIC_API_BASE", "ANTHROPIC_BASE_URL")):
            raise ValueError("provider endpoint overrides are outside this protocol")
        self.key = os.environ.get("ANTHROPIC_API_KEY")
        if not self.key:
            raise ValueError(
                "Anthropic credential unavailable; keep credentials outside the workspace"
            )

    def post(self, endpoint, payload, timeout):
        if endpoint not in ("/v1/messages", "/v1/messages/count_tokens"):
            raise ValueError("unsupported provider endpoint")
        connection = http.client.HTTPSConnection(
            "api.anthropic.com",
            timeout=timeout,
            context=ssl.create_default_context(cafile=certifi.where()),
        )
        try:
            connection.request(
                "POST",
                endpoint,
                canonical(payload),
                {
                    "x-api-key": self.key,
                    "anthropic-version": API_VERSION,
                    "content-type": "application/json",
                },
            )
            response = connection.getresponse()
            raw = response.read(8 * 1024**2 + 1)
            if response.status != 200 or len(raw) > 8 * 1024**2:
                raise ConnectionError(f"Provider HTTP {response.status}; no automatic retry")
            return json.loads(raw)
        finally:
            connection.close()


def run(root, client, *, provider=None, qualify=verify_current_provider, clock=time.monotonic):
    root = Path(root)
    require_authorization(root)
    config = read(root / "config.json")
    limits = Limits(**config["limits"])
    comparison = config.get("comparison")
    if comparison and comparison["arm"] != "agent":
        raise ValueError("model can run only in the sealed agent arm")
    host = root / "host"
    if host.exists():
        raise ValueError(
            "fresh host state required; prior conversation or scratch cannot be resumed"
        )
    host.mkdir()
    money = Money(host / "model-ledger.json", config["run_id"], limits.model_usd)
    controller = Controller(root, client, money.status)
    system = INDEPENDENT_SYSTEM if controller.independent else SYSTEM
    if controller.target_free:
        system += CONTROLLED_CONFIRMATION + TARGET_FREE_FINISH
        if controller.per_filter_timing_margin is not None:
            system += (
                "\nPer-filter timing controls are diagnostic. Overall and order controls "
                "determine timing qualification."
            )
    elif controller.per_filter_timing_margin is not None:
        system += DIAGNOSTIC_FINISH.format(margin=controller.per_filter_timing_margin)
    elif controller.independent:
        system += CONTROLLED_CONFIRMATION + (
            TARGET_FINISH if controller.freeze_latency_target is not None else STRUCTURE_FINISH
        )
    share = (comparison or {}).get("optimizable_latency_share", 1)
    if comparison and "latency_reduction_target" in comparison:
        scope = (
            "over all seven equally weighted conditions"
            if share == 1
            else "over the full traffic mix"
        )
        system += (
            f"\nYour target is at least {comparison['latency_reduction_target']:.0%} lower "
            f"mean request latency versus native search {scope}. "
            "Assess the target using controlled native timings."
        )
    if share < 1:
        system += (
            f"\nThe seven measured conditions account for {share:.0%} of native workload time. "
            "The remaining traffic continues natively. Use each candidate's workload timing "
            "estimate for overall savings. The recall cap "
            "still applies on the measured policy-eligible cases."
        )
    if controller.max_loss is None:
        system += "\nThis stage requires native recall on every measured case."
    else:
        system += (
            f"\nThe maximum relative loss in mean recall@10 is {controller.max_loss:.0%}. "
            "Average policy and native recall over the same cases, including continuations. "
            "Individual queries or filters can lose more. Judge recall on the whole panel "
            "and seek the largest latency reduction within budget."
        )
    discovery_guidance = (comparison or {}).get("discovery_guidance", False)
    if discovery_guidance:
        system += DISCOVERY_GUIDANCE
    if comparison and comparison.get("timing_design"):
        system = system.replace(
            "adjacent randomized native pairs",
            "native pairs separated by other development vectors",
        )
    if comparison and not controller.independent:
        system += (
            "\nThe controller starts by collecting a common fresh development panel. "
            "Use fit_batch for cheap grouped first-stop feedback. Prioritize follow-up "
            "measurements where candidates disagree, where early stops could save work, "
            "and where apparent convergence hid a recall loss. Propose alternate policies "
            "when the same-run evidence supports them. Call screen_quality with policy_paths only "
            "to use the reserved development screening panel. Read same-run artifacts "
            "for detail. The controller periodically restarts model context at a "
            "completed tool boundary using a compact state. Record hypotheses and "
            "next steps using plan_search so they survive that transition."
        )
    if controller.revision and not controller.independent:
        if controller.intermediate_groups:
            system += (
                "\nScreen candidates early enough to budget for repairs. Use confirm_intermediate "
                "for the larger quality-only panel. confirm also performs this check first. "
                "On a failure, investigate_stop and evaluate_revision use all original failures "
                "and fresh repair vectors. list_queries gives ordinary research handles. "
                "Full confirmation checks fresh repair groups last and preserves untouched "
                "groups when a candidate fails. Reserve query and model budget for confirmation."
            )
        system += (
            "\nThis is a single agent-directed experiment. Explore high-upside policies "
            "and preserve useful early stops while refining the risky regions. "
            "Exploratory recall and count losses are expected signals for the next experiment. "
            "Use investigate_stop to measure the failing case and comparable successful "
            "stops at the original checkpoint and later checkpoints. Check recovery using "
            "measured prefixes because recall can vary nonmonotonically. Use evaluate_revision "
            "to test each change alongside its parent on all original failures and fresh "
            "development vectors. Inspect fixed, persistent and newly introduced losses, retained "
            "safe stops, and native-time coverage on each panel separately. Start quality-only and "
            "request timing blocks on fresh vectors for promising revisions. "
            "Try alternate runtime features or guarded later stops where evidence "
            "supports them. Before voluntary abstention with resources left, investigate "
            "a measured failed stop on a failing panel if available and test a linked revision. "
            "Reserve resources for full confirmation. The recall objective and per-case count "
            "requirement apply to the frozen policy and its final evaluation."
        )
    if controller.breadth:
        system += (
            "\nWhen an incumbent passes intermediate quality and has early stops, use "
            "extend_incumbent on an inactive filter. It keeps the incumbent fixed, acquires "
            "new prefix labels and compares a single extension on disjoint development groups. "
            "Use the paired work and quality evidence to select a finalist for timing. "
            "\nThe opening portfolio was fitted on fresh observations and screened natively. "
            "Compare mean recall loss, stop patterns and native-time coverage. Two linked repair "
            "tests have first claim on discovery resources. Use propose_policy to test any legal "
            "program. Try different schedules, state, or features. After six calls without a new "
            "candidate or confirmation, the next tools focus on native testing. On each context "
            "change, failure_memory lists recurring development handles, filters and actual first "
            "stops. Ground each repair in a measured failing decision. Check stop_changes for the "
            "parent and child checkpoint and quality losses. A moved stop may still lose quality. "
            "Use those handles only to diagnose shared causal rules. Use confirm for "
            "promising policies within the recall budget."
        )
    messages = [
        {
            "role": "user",
            "content": (
                "Start this fresh discovery run. Inspect the static task, "
                "plan your research, and acquire your own evidence."
            ),
        }
    ]
    write(
        host / "initial-conversation.json",
        {
            "system": system,
            "messages": messages,
            "run_id": config["run_id"],
            "inherited_messages": 0,
        },
    )
    reason = "incomplete"
    started = clock()
    history = []
    bootstrap_receipt = {}
    calls_in_phase = 0
    rounds_at_refresh = 0
    idle_calls = 0
    repair_attempts = 0
    slot_id = slot_holdback = None
    qualification_only = False
    previous_prefix = None
    try:
        worker = client.status()
        if worker.get("status") != "running" or worker.get("run_id") != config["run_id"]:
            raise ValueError("model cannot run without its matching fresh worker")
        qualify(host / "provider-check", RATES, API_VERSION, INFERENCE)
        provider = provider or Provider()
        if comparison and not controller.independent:
            from .comparison import bootstrap

            bootstrap_receipt = bootstrap(controller, comparison)
            if controller.breadth:
                from . import breadth

                controller.state["opening"] = breadth.opening(controller)
                write(controller.path, controller.state)
                write(host / "opening.json", controller.state["opening"])
            write(host / "comparison-bootstrap.json", bootstrap_receipt)
            messages.append(
                {"role": "user", "content": canonical(controller.compact_state()).decode()}
            )
        while not controller.state["terminal"]:
            calls_completed = len(money.state["calls"])
            awaiting_first = controller.independent and not controller.state["candidates"]
            if awaiting_first and calls_completed >= FIRST_SCREEN_CALL_LIMIT:
                reason = "first_screen_deadline_missed"
                break
            resources = client.status()
            if resources.get("status") != "running":
                reason = "worker_closed"
                break
            remaining = min(
                resources["discovery_seconds_remaining"],
                limits.discovery_seconds - (clock() - started),
            )
            if remaining <= 60:
                reason = "discovery_time_exhausted"
                break
            client.call("heartbeat")
            identity = uuid.uuid4().hex
            offered = controller.tools
            instruction = system
            if awaiting_first:
                clock_note = (
                    f"Model call {calls_completed + 1} of {FIRST_SCREEN_CALL_LIMIT} "
                    "before the first-screen deadline."
                )
                message = messages[-1]
                if isinstance(message["content"], str):
                    message["content"] += "\n" + clock_note
                else:
                    message["content"].append({"type": "text", "text": clock_note})
            holdback = 0
            repair = None
            if controller.breadth:
                before = breadth.progress(controller)
                pending = max(0, 2 - len(controller.state["revisions"]))
                repair = breadth.repair_parent(controller) if pending else None
                if repair:
                    cid, failed = repair
                    breadth.prepare_repair(controller, cid, failed)
                    if slot_id != pending:
                        slot_id = pending
                        tranche = money.state["cap"] // 6
                        slot_holdback = max(
                            (pending - 1) * tranche,
                            money.state["cap"] - money.state["charged"] - tranche,
                        )
                    holdback = slot_holdback
                    if repair_attempts >= 3:
                        breadth.guard_failed_cells(controller, cid)
                        repair_attempts = 0
                        continue
                    offered = [t for t in offered if t["name"] == "propose_policy"]
                    instruction += (
                        f"\nThis reserved turn tests a repair of {cid}. Use propose_policy with "
                        f"base_candidate_id={cid} and linked_repair=true. Your Python receives the "
                        "parent as policy. Read the parent and current-run evidence in the sandbox "
                        "if needed. Implement a causal change that retains useful stops. "
                        "Observed failing cells: "
                        + canonical(breadth.repair_brief(controller, cid)).decode()
                    )
                else:
                    holdback = pending * (money.state["cap"] // 6)
                    full_attempted = any(
                        c.get("confirmation", {}).get("full_quality")
                        for c in controller.state["candidates"].values()
                    )
                    if full_attempted and resources["discovery_queries_remaining"] < resources.get(
                        "minimum_confirmation_queries", 0
                    ):
                        offered = [t for t in offered if t["name"] == "finish"]
                        instruction += (
                            "\nFull development confirmation has run. The remaining queries cannot "
                            "admit another. Freeze an eligible policy or abstain."
                        )
                    elif qualification_only or (
                        not pending and money.state["cap"] - money.state["charged"] < 600_000
                    ):
                        holdback = 0
                        offered = [t for t in offered if t["name"] in ("confirm", "finish")]
                        instruction += (
                            "\nOnly confirmation and freeze remain within the model budget."
                        )
                    elif idle_calls >= 6:
                        offered = [
                            t
                            for t in offered
                            if t["name"]
                            in (
                                "propose_policy",
                                "screen_quality",
                                "evaluate_revision",
                                "extend_incumbent",
                                "confirm",
                                "confirm_intermediate",
                                "finish",
                            )
                        ]
                        instruction += (
                            "\nChoose a new compiled experiment, promote a candidate or finish."
                        )
            if controller.breadth:
                # Provider-signed thinking blocks are bound to the exact system/tool prefix.
                # Change phases only across a completed turn, using same-run public evidence.
                prefix = digest([instruction, offered])
                if previous_prefix is not None and prefix != previous_prefix:
                    history.extend(messages)
                    messages = [
                        {
                            "role": "user",
                            "content": "Continue from these measurements.\n"
                            + canonical(controller.compact_state()).decode(),
                        }
                    ]
                    calls_in_phase = 0
                previous_prefix = prefix
            payload = {
                "model": MODEL,
                "system": instruction,
                "tools": offered,
                "messages": messages,
                **INFERENCE,
            }
            count_payload = {
                k: payload[k] for k in ("model", "system", "tools", "messages", "thinking")
            }
            counted = provider.post("/v1/messages/count_tokens", count_payload, min(60, remaining))
            write(
                host / "calls" / identity / "count.json",
                {"request_sha256": digest(count_payload), **counted},
            )
            try:
                payload["max_tokens"] = money.reserve(
                    identity, counted["input_tokens"], limits.output_tokens, holdback=holdback
                )
            except ValueError:
                if repair and holdback and counted["input_tokens"] < 900000:
                    breadth.guard_failed_cells(controller, repair[0])
                    repair_attempts = 0
                    continue
                if holdback and not repair and not qualification_only and controller.breadth:
                    qualification_only = True
                    continue
                reason = "model_budget_or_context_exhausted"
                break
            write(host / "calls" / identity / "request.json", payload)
            answer = provider.post("/v1/messages", payload, min(600, remaining - 30))
            write(host / "calls" / identity / "response.json", answer)
            money.settle(identity, answer["usage"])
            calls_in_phase += 1
            if answer.get("model") != MODEL:
                raise ValueError("provider returned a different model")
            # Preserve thinking/signature blocks byte-for-byte as JSON values.
            content = answer["content"]
            messages.append({"role": "assistant", "content": content})
            if answer.get("stop_reason") != "tool_use":
                if repair:
                    breadth.guard_failed_cells(controller, repair[0])
                    history.extend(messages)
                    messages = [
                        {"role": "user", "content": canonical(controller.compact_state()).decode()}
                    ]
                    repair_attempts = calls_in_phase = 0
                    continue
                reason = (
                    "truncated_output"
                    if answer.get("stop_reason") == "max_tokens"
                    else "model_ended_without_finish"
                )
                break
            results = []
            for block in content:
                if block["type"] != "tool_use":
                    continue
                if controller.state["terminal"]:
                    break
                resource = client.status()
                if resource["discovery_seconds_remaining"] <= 60:
                    reason = "discovery_time_exhausted_before_tool"
                    break
                client.call("heartbeat")
                if repair and (
                    block["name"] != "propose_policy"
                    or block["input"].get("base_candidate_id") != repair[0]
                    or block["input"].get("linked_repair") is not True
                    or len(results) > 0
                ):
                    result = {"error": "Use one linked proposal for the assigned repair parent."}
                elif block["name"] not in {t["name"] for t in offered}:
                    result = {"error": "Choose a tool available in the current phase."}
                else:
                    result = controller.call(block["id"], block["name"], block["input"])
                    if awaiting_first and result.get("candidate_ids"):
                        ids = result["candidate_ids"]
                        write(
                            host / "first-screen.json",
                            {
                                "run_id": config["run_id"],
                                "model_call": identity,
                                "call_number": calls_completed + 1,
                                "tool": block["name"],
                                "tool_use_id": block["id"],
                                "candidate_ids": ids,
                                "policy_hashes": [
                                    controller.state["candidates"][i]["hash"] for i in ids
                                ],
                                "native_request_id": controller.state["rounds"][-1]["request_id"],
                            },
                        )
                        awaiting_first = False
                results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": block["id"],
                        "content": canonical(result).decode(),
                    }
                )
                if not controller.state["terminal"]:
                    client.call("heartbeat")
            if controller.breadth:
                advanced = breadth.progress(controller) != before
                idle_calls = 0 if advanced else idle_calls + 1
                repair_attempts = repair_attempts + 1 if repair and not advanced else 0
            if not results:
                break
            messages.append({"role": "user", "content": results})
            write(host / "conversation.json", history + messages)
            if not controller.state["terminal"]:
                client.call("heartbeat")
                if (
                    comparison
                    and calls_in_phase >= 6
                    and len(results) == sum(item["type"] == "tool_use" for item in content)
                ):
                    history.extend(messages)
                    refresh = "Continue this same research run from the current state.\n"
                    rounds = len(controller.state["rounds"])
                    if discovery_guidance and rounds == rounds_at_refresh:
                        refresh += DISCOVERY_REMINDER
                    messages = [
                        {
                            "role": "user",
                            "content": refresh + canonical(controller.compact_state()).decode(),
                        }
                    ]
                    rounds_at_refresh = rounds
                    calls_in_phase = 0
        if reason in {
            "discovery_time_exhausted",
            "discovery_time_exhausted_before_tool",
            "model_budget_or_context_exhausted",
        }:
            controller.freeze_at_budget_limit(reason)
        if controller.state["terminal"]:
            reason = controller.state["terminal"]["status"]
    except Exception as error:
        reason = "incomplete_error"
        write(
            host / "error.json",
            {"type": type(error).__name__, "detail": str(error), "automatic_retry": False},
        )
    finally:
        money.state["closed"] = True
        money.save()
        write(host / "conversation.json", history + messages)
        if not (host / "freeze.json").exists():
            write(
                host / "freeze.json",
                {
                    "run_id": config["run_id"],
                    "policy": empty_policy(),
                    "test_feedback_seen": False,
                    "disposition": {
                        "status": "incomplete",
                        "reason": reason,
                        "candidate_id": None,
                        "performance_claim": False,
                    },
                },
            )
        result = {
            "run_id": config["run_id"],
            "status": reason,
            "model_closed": True,
            "freeze_sha256": digest(read(host / "freeze.json")),
            **money.status(),
            **(
                {
                    "model_calls": len(money.state["calls"]),
                    "initial_handles_sha256": bootstrap_receipt.get("initial_handles_sha256"),
                }
                if comparison
                else {}
            ),
        }
        write(host / "model-closed.json", result)
    return result
