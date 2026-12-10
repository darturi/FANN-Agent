"""Opus research tools: collect first, fit from own observations, confirm, then freeze."""

import json
import re
import subprocess
import uuid
from pathlib import Path

from fannagent.api.broad_policy import validate

from .comparison import INDEPENDENT_MODE, REVISION_MODE, panel_groups, target_free_discovery
from .core import FILTERS, Limits, append_evidence, digest, read, write
from .feedback import first_stop_summary, preserves_quality
from .revision import (
    investigate,
    record_stop_changes,
    review_abstention,
    revision_outcomes,
    revision_panel,
)
from .search import (
    best_qualified,
    confirmation_rank,
    coverage_complete,
    native_timing,
    quality_ok,
    stopping_review,
    structure,
)

SYSTEM = """Discover a deployable broad-stop.v3 ANN stopping policy from a CLEAN START.
You initially have only static task/query handles and generic software. No prior-run
observations, labels, native work/latency summaries, fitted policies, thresholds,
agent conversations, scratch files or oracle artifacts are available. Acquire your
own evidence with acquire/profile_features; every native/exact operation is charged.
Only development queries may be used during discovery. Truth is private scoring only.
Never present unexecuted prefix labels as observations, interpolate labels, or
assume recall is monotone. Learned rules may generalize; keep their measured
validation scope explicit and treat unmeasured predictions as hypotheses.

Control the research strategy. Begin with a search plan: acquisition questions,
alternative hypothesis families, validation, feature cost, and allocation of budget.
Use representative groups across ALL seven conditions; select checkpoint schedules
from evidence rather than a fixed legacy grid. Update the plan after feedback.
Generic fit_policy supports threshold, linear and nonlinear interval/tree programs,
with grouped cross-validation. You may also implement other methods using offline
NumPy/Python. These helpers contain no benchmark-trained models or parameters.
Investigate cheap features and collector overhead measured in this run. Fit quality,
stop coverage and saved work are diagnostics; complete measured request latency is
the optimization target. Avoid a portfolio of only tiny threshold variants.

The deployment language has all 13 causal features, arithmetic/Boolean expressions,
checkpoints 1..4096, 32 query-local registers, 8MiB source, 131072 nodes, depth64,
4MiB tables, 16M query fuel. No IDs, labels, future features, I/O or index mutations
at runtime. Fault/fuel exhaustion continues native. Previous-frame features depend
on the preceding DECLARED checkpoint; never mix observations from other schedules.

Use screen_quality to screen one to four compiled policies cheaply. Inspect paired mean
recall and early-stop coverage weighted by native reference time. Use evaluate to measure latency.
Exploratory quality failures return per-case counterexamples and do not suppress
other candidates' feedback. Timings use independently randomized same-reader blocks
with adjacent randomized native pairs, matched continuation, clone and empty
controls. Failed controls mean INCONCLUSIVE, not a winning point estimate.
Request another predeclared block
batch or refine the strategy when justified by the remaining resources.

Before a policy can be frozen, confirm it on ALL development cases under the run's
recall objective. Preserve each native result count, avoid faults and fuel exhaustion,
and show controlled timing improvement against native
and matched continuation. Normal finish requires multiple evaluation rounds and
distinct program structures plus a substantive stopping report. Use available budget
when a promising alternative remains; there is no fixed total candidate quota.
Resource exhaustion may end search incomplete or with abstention, never with an
invented qualified win. Inspect remaining query, dollar and time budgets regularly.
The frozen policy is evaluated once on protected cohorts; no final feedback is
returned to you. Never request or use a hindsight oracle during discovery.
"""


def spec(name, description, properties, required):
    return {
        "name": name,
        "description": description,
        "input_schema": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        },
    }


STR = {"type": "string"}
STRS = {"type": "array", "items": STR}
REPORT_KEYS = (
    "alternatives_considered",
    "acquisition_coverage",
    "cost_evidence",
    "why_more_search_not_worth_cost",
    "reason",
)
TOOLS = [
    spec("inspect_state", "Budgets, progress, hypotheses and candidate status.", {}, []),
    spec(
        "list_queries",
        "Static development handles only; no empirical information.",
        {"offset": {"type": "integer"}, "limit": {"type": "integer"}},
        [],
    ),
    spec(
        "plan_search",
        "Register or revise acquisition, hypotheses, validation and budget plans.",
        {"plan": STR},
        ["plan"],
    ),
    *[
        spec(
            name,
            description,
            {
                "handles": STRS,
                "checkpoints": {"type": "array", "items": {"type": "integer"}},
                "features": STRS,
            },
            ["handles", "checkpoints", "features"],
        )
        for name, description in [
            ("acquire", "Execute requested development observations and prefix labels."),
            (
                "profile_features",
                "Acquire evidence and measure the requested collector cost with controls.",
            ),
        ]
    ],
    spec(
        "fit_policy",
        "Fit a generic model using ONLY same-run observations; save a normal v3 artifact.",
        {
            "method": {"type": "string", "enum": ["threshold", "linear", "tree"]},
            "features": STRS,
            "checkpoints": {"type": "array", "items": {"type": "integer"}},
            "name": STR,
            "depth": {"type": "integer"},
            "min_leaf": {"type": "integer"},
            "costs": {"type": "object", "additionalProperties": {"type": "number"}},
        },
        ["method", "features", "checkpoints", "name"],
    ),
    spec(
        "fit_batch",
        "Rank fixed checkpoints and learned policies by grouped first-stop replay.",
        {
            "name": STR,
            "checkpoints": {"type": "array", "items": {"type": "integer"}},
            "features": STRS,
        },
        ["name", "checkpoints", "features"],
    ),
    spec(
        "research_python",
        "Offline NumPy/Python, 240 seconds, 2GiB; evidence/task/API read-only.",
        {"code": STR},
        ["code"],
    ),
    spec(
        "screen_quality",
        "Score first stops on development handles with same-run native time weights. "
        "Returns per-policy quality and coverage without timing blocks.",
        {"policy_paths": STRS, "handles": STRS},
        ["policy_paths"],
    ),
    spec(
        "evaluate",
        "Exploratory per-case quality plus controlled timing; no all-or-nothing quality gate.",
        {"policy_paths": STRS, "handles": STRS, "blocks": {"type": "integer"}},
        ["policy_paths"],
    ),
    spec(
        "confirm",
        "Full development quality and larger independent timing order/panel.",
        {"candidate_id": STR, "blocks": {"type": "integer"}},
        ["candidate_id"],
    ),
    spec(
        "finish",
        "Freeze a confirmed winner, or abstain with an evidence-based stopping report.",
        {
            "candidate_id": {"type": ["string", "null"]},
            "report": {
                "type": "object",
                "properties": {k: STR for k in REPORT_KEYS},
                "required": list(REPORT_KEYS),
                "additionalProperties": False,
            },
        },
        ["candidate_id", "report"],
    ),
]

REVISION_TOOLS = [
    spec(
        "extend_incumbent",
        "Fit one rule on fresh development groups for an inactive filter "
        "of a same-run incumbent that passed intermediate quality. Compare both policies "
        "on a separate fresh panel and retain the full confirmation budget.",
        {"candidate_id": STR, "filter": {"type": "integer", "enum": list(FILTERS)}},
        ["candidate_id", "filter"],
    ),
    spec(
        "investigate_stop",
        "Remeasure a failed development stop and nearby successful stops on the same filter.",
        {
            "candidate_id": STR,
            "handle": STR,
            "later_checkpoints": {"type": "array", "items": {"type": "integer"}},
            "features": STRS,
        },
        ["candidate_id", "handle", "later_checkpoints", "features"],
    ),
    spec(
        "evaluate_revision",
        "Compare parent and child on original failures and fresh development vectors. "
        "Default is quality-only. Supply blocks to time just the fresh panel.",
        {
            "parent_candidate_id": STR,
            "policy_path": STR,
            "hypothesis": STR,
            "blocks": {"type": "integer"},
        },
        ["parent_candidate_id", "policy_path", "hypothesis"],
    ),
]

PROPOSE_TOOL = spec(
    "propose_policy",
    "Native-test an authored policy in one call. The isolated Python snippet "
    "receives a mutable dictionary named policy copied from base_candidate_id. Modify policy or "
    "replace it. Set linked_repair for paired testing on the parent's failures and fresh vectors.",
    {
        "base_candidate_id": STR,
        "code": STR,
        "hypothesis": STR,
        "linked_repair": {"type": "boolean"},
    },
    ["base_candidate_id", "code", "hypothesis", "linked_repair"],
)

INTERMEDIATE_TOOL = spec(
    "confirm_intermediate",
    "Check one screened candidate on the sealed intermediate panel, without timing. "
    "Use evaluate_revision to compare repairs on the original failures and fresh vectors.",
    {"candidate_id": STR},
    ["candidate_id"],
)

SUBMIT_TOOL = spec(
    "submit_policy",
    "Compile and test your complete broad-stop.v3 policy on the common development screen. "
    "Pass its JSON text and the hypothesis you are testing. No parent is required.",
    {"policy_json": STR, "hypothesis": STR},
    ["policy_json", "hypothesis"],
)


def check_arguments(schema, value):
    kinds = {
        "object": dict,
        "array": list,
        "string": str,
        "integer": int,
        "number": (int, float),
        "boolean": bool,
        "null": type(None),
    }
    declared = schema.get("type")
    declared = declared if isinstance(declared, list) else [declared]
    if declared != [None] and not any(
        type(value) in (kinds[t] if isinstance(kinds[t], tuple) else (kinds[t],)) for t in declared
    ):
        raise ValueError("tool argument has the wrong type")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError("unsupported tool argument")
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        if not set(schema.get("required", ())) <= set(value):
            raise ValueError("missing tool arguments")
        if schema.get("additionalProperties") is False and not set(value) <= set(properties):
            raise ValueError("unexpected tool arguments")
        for k, v in value.items():
            check_arguments(properties.get(k, schema.get("additionalProperties", {})), v)
    if isinstance(value, list):
        for v in value:
            check_arguments(schema["items"], v)


class Workspace:
    def __init__(self, root, image, limits):
        self.root, self.image, self.limits = Path(root).resolve(), image, limits
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
            raise ValueError("research image must be pinned by digest")

    def execute(self, code, timeout=None):
        if not isinstance(code, str) or not 1 <= len(code.encode()) <= 65536:
            raise ValueError("bounded Python source required")
        identity = uuid.uuid4().hex
        directory = self.root.parent / "host/research" / identity
        directory.mkdir(parents=True)
        (directory / "source.py").write_text(code)
        args = [
            "docker",
            "run",
            "--pull=never",
            "--interactive",
            "--rm",
            "--cidfile",
            str(directory / "cid"),
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "128",
            "--memory",
            str(self.limits.research_memory_mib) + "m",
            "--cpus",
            "1",
            "--user",
            f"{__import__('os').getuid()}:{__import__('os').getgid()}",
            "--tmpfs",
            "/tmp:rw,nosuid,size=256m",
            "--workdir",
            "/workspace",
            "--mount",
            f"type=bind,src={self.root},dst=/workspace",
        ]
        for name in ("api", "evidence", "task.json"):
            args += ["--mount", f"type=bind,src={self.root / name},dst=/workspace/{name},readonly"]
        args += [
            "--env",
            "PYTHONPATH=/workspace/api",
            "--env",
            "OPENBLAS_NUM_THREADS=1",
            "--env",
            "OMP_NUM_THREADS=1",
            "--entrypoint",
            "python",
            self.image,
            "-B",
            "-",
        ]
        try:
            result = subprocess.run(
                args,
                input=code,
                text=True,
                capture_output=True,
                timeout=min(self.limits.research_seconds, timeout or self.limits.research_seconds),
            )
            answer = {
                "exit_code": result.returncode,
                "output": (result.stdout + result.stderr)[-16000:],
            }
        except subprocess.TimeoutExpired:
            if (directory / "cid").exists():
                subprocess.run(
                    ["docker", "rm", "-f", (directory / "cid").read_text().strip()],
                    capture_output=True,
                    timeout=30,
                )
            answer = {
                "exit_code": "timeout",
                "output": "Research timeout; completed files remain. No native action dispatched.",
            }
        write(directory / "receipt.json", answer)
        return answer

    def policy(self, name):
        path = (self.root / name).resolve(strict=True)
        if not path.is_relative_to(self.root / "policies") or path.stat().st_size > 8 * 1024**2:
            raise ValueError("bounded policy file must be under policies/")
        return validate(read(path))


class Controller:
    def __init__(self, root, client, budget_status=lambda: {}):
        self.root, self.client = Path(root), client
        self.budget_status = budget_status
        config = read(self.root / "config.json")
        self.run_id, self.limits = config["run_id"], Limits(**config["limits"])
        self.conditions = config.get("conditions", FILTERS)
        self.max_loss = config.get("max_relative_mean_recall_loss")
        self.comparison = config.get("comparison")
        mode = (self.comparison or {}).get("mode")
        self.per_filter_timing_margin = (self.comparison or {}).get("per_filter_timing_margin")
        self.independent = mode == INDEPENDENT_MODE
        self.target_free = target_free_discovery(self.comparison or {})
        self.freeze_latency_target = (
            self.comparison["latency_reduction_target"]
            if self.independent and self.comparison.get("freeze_on_development_target")
            else None
        )
        self.revision = mode in (INDEPENDENT_MODE, REVISION_MODE)
        self.tools = TOOLS + REVISION_TOOLS if self.revision else TOOLS
        self.path = self.root / "host/search.json"
        if self.path.exists():
            raise ValueError("fresh controller required; no imported conversations or search state")
        self.state = {
            "run_id": self.run_id,
            "plans": [],
            "rounds": [],
            "candidates": {},
            "receipts": {},
            "terminal": None,
            "observed_filters": [],
        }
        if self.revision:
            self.development = {
                row["handle"]: row for row in read(self.root / "agent/task.json")["queries"]
            }
            _, groups = panel_groups(self.development.values(), self.comparison)
            self.screen_groups = set(groups["screen"])
            self.intermediate_groups = set(groups["intermediate"])
            self.repair_groups = set(groups["repair"])
            if self.intermediate_groups:
                self.tools = self.tools + [INTERMEDIATE_TOOL]
            self.state.update(measured_groups=[], investigations=[], revisions=[])
        self.breadth = bool(self.comparison and self.comparison.get("breadth_first"))
        if self.breadth:
            self.tools = self.tools + [PROPOSE_TOOL]
        if self.independent:
            self.tools = [
                t
                for t in self.tools
                if t["name"] not in {"fit_policy", "fit_batch", "extend_incumbent"}
            ] + [SUBMIT_TOOL]
        if self.per_filter_timing_margin is not None:
            self.tools = [
                {
                    **tool,
                    "description": "Nominate your finalist for evaluation or record an abstention.",
                }
                if tool["name"] == "finish"
                else tool
                for tool in self.tools
            ]
        self.workspace = Workspace(
            self.root / "agent", read(self.root / "deployment.json")["research_image"], self.limits
        )
        write(self.path, self.state)

    def call(self, identity, name, args):
        signature = digest([name, args])
        if identity in self.state["receipts"]:
            prior = self.state["receipts"][identity]
            if prior["signature"] != signature or prior["status"] != "complete":
                raise ValueError("unknown/conflicting tool delivery; never redispatch")
            return prior["answer"]
        if self.state["terminal"]:
            raise ValueError("discovery already ended")
        self.state["receipts"][identity] = {"signature": signature, "status": "open"}
        write(self.path, self.state)
        try:
            tool = next((t for t in self.tools if t["name"] == name), None)
            if tool is None:
                raise ValueError("unknown tool")
            check_arguments(tool["input_schema"], args)
            answer = self._call(name, args)
        except (ValueError, KeyError, FileNotFoundError) as error:
            answer = {"error": str(error)}
        self.state["receipts"][identity].update(status="complete", answer=answer)
        write(self.path, self.state)
        return answer

    def remote(self, payload):
        result = self.client.action(payload)
        if (
            result.get("status") == "rejected"
            and result.get("run_id") == self.run_id
            and result.get("payload_sha256") == digest(payload)
        ):
            raise ValueError("Native admission rejected before execution: " + result["error"])
        if (
            result.get("run_id") != self.run_id
            or result.get("payload_sha256") != digest(payload)
            or result.get("status") != "complete"
        ):
            raise RuntimeError("native result failed binding/settlement; stop without retry")
        append_evidence(self.root / "agent", self.run_id, result)
        if self.revision:
            measured = {row["group"] for row in result["quality"]}
            measured.update(self.development[h]["group"] for h in payload["handles"])
            self.state["measured_groups"] = sorted(set(self.state["measured_groups"]) | measured)
        self.state["observed_filters"] = sorted(
            set(self.state["observed_filters"])
            | {r["filter"] for key in ("evidence", "quality") for r in result.get(key, [])}
        )
        directory = self.root / "agent/evidence" / result["request_id"]
        for key in ("quality", "samples"):
            rows = result.get(key, [])
            write(
                directory / (key + ".json"),
                {"run_id": self.run_id, "request_id": result["request_id"], "records": rows},
            )
        if result["quality"]:
            result["first_stop"] = first_stop_summary(
                result["quality"], result["samples"], max_loss=self.max_loss
            )
            write(directory / "first-stop-summary.json", result["first_stop"])
        if self.comparison and result["timing"]:
            write(directory / "timing-summary.json", result["timing"])
        return result

    def feedback(self, result):
        rows = result["quality"]
        failures = [r for r in rows if not preserves_quality(r)]
        timing = result["timing"]
        if self.comparison and timing:
            timing = {
                "controls_pass": timing["controls_pass"],
                **{
                    key: timing[key]
                    for key in (
                        "measurement_design",
                        "small_effect_controls",
                        "per_filter_controls",
                    )
                    if key in timing
                },
                "families": {
                    f: {key: row[key] for key in ("all", "workload", "matched") if key in row}
                    for f, row in timing["families"].items()
                    if f.startswith("candidate:")
                },
            }
        return {
            "query_cost": result["ledger"]["requests"][result["request_id"]],
            "quality_cases": len(rows),
            "quality_failure_cases": len(failures),
            "counterexamples": failures[:8],
            "first_stop_by_panel": {
                panel: {family: summary["all"] for family, summary in families.items()}
                for panel, families in result["first_stop"].items()
            },
            "per_filter_feedback": f"evidence/{result['request_id']}/first-stop-summary.json",
            "timing": timing,
            "complete_feedback_directory": "evidence/" + result["request_id"],
            "full_quality": result["full_quality"],
            "budgets": self.budget_status(),
        }

    def compact_state(self):
        coverage = {}
        with (self.root / "agent/evidence/observations.jsonl").open() as stream:
            for line in stream:
                row = json.loads(line)
                if row["kind"] == "acquisition":
                    coverage.setdefault(str(row["filter"]), {}).setdefault(
                        row["checkpoint"], set()
                    ).add(row["group"])
        from .breadth import failure_memory

        worker = self.client.status()
        candidates = []
        for key, candidate in list(self.state["candidates"].items())[-8:]:
            result = (
                candidate.get("confirmation")
                or candidate.get("intermediate")
                or candidate["screen_result"]
            )
            family = candidate.get("screen_family", "candidate:0")
            if candidate.get("confirmation") or candidate.get("intermediate"):
                family = "candidate:0"
            timing = result["timing"]
            estimate = native_timing(timing, family) if timing else {}
            panels = result["first_stop"]
            representative = panels["fresh"] if "fresh" in panels else next(iter(panels.values()))
            candidate_data = {
                "candidate_id": key,
                "policy_path": candidate.get("policy_path"),
                "confirmed": bool(candidate.get("confirmation", {}).get("full_quality")),
                "timing_controls_pass": timing["controls_pass"] if timing else None,
                "safe_stop_native_reference_pct": {
                    panel: families[family]["all"]["safe_stop_native_reference_pct"]
                    for panel, families in result["first_stop"].items()
                },
                "quality_by_panel": {
                    panel: {
                        k: families[family]["all"][k]
                        for k in (
                            "native_mean_recall",
                            "policy_mean_recall",
                            "relative_mean_recall_loss",
                            "quality_pass",
                        )
                    }
                    for panel, families in result["first_stop"].items()
                },
                "quality_pass": representative[family]["all"]["quality_pass"]
                and all(
                    not (
                        p[family]["all"]["result_count_losses"]
                        or p[family]["all"]["resource_fault_cases"]
                    )
                    for p in panels.values()
                ),
                "savings_percent": estimate.get("savings_percent"),
                "feedback": "evidence/" + result["request_id"],
            }
            if self.revision and self.intermediate_groups:
                candidate_data["intermediate_quality_pass"] = (
                    quality_ok(candidate["intermediate"], "candidate:0", self.max_loss)
                    if "intermediate" in candidate
                    else None
                )
            if self.breadth:
                candidate_data["failed_stops"] = [
                    {"handle": r["handle"], "filter": r["filter"], "checkpoint": r["checkpoint"]}
                    for r in result["quality"]
                    if r["family"] == family and not preserves_quality(r)
                ][:4]
            candidates.append(candidate_data)
        return {
            "coverage_groups_by_filter_and_checkpoint": {
                t: {str(point): len(points[point]) for point in sorted(points)[:32]}
                for t, points in coverage.items()
            },
            "max_relative_mean_recall_loss": self.max_loss,
            "latest_plan": (self.state["plans"] or [""])[-1][:3000],
            "evaluation_rounds": len(self.state["rounds"]),
            "recent_candidates": candidates,
            **({"best_qualified_policy": self.qualified_incumbent()} if self.target_free else {}),
            **(
                {
                    "opening": self.state.get("opening"),
                    "screen_board": self.breadth_board(),
                    "failure_memory": failure_memory(self),
                }
                if self.breadth
                else {}
            ),
            "latest_portfolio": self.state.get("latest_portfolio", [])[:8],
            "worker": {
                k: worker.get(k)
                for k in (
                    "status",
                    "discovery_queries_remaining",
                    "discovery_seconds_remaining",
                    "minimum_confirmation_queries",
                    "queries_charged",
                )
            },
            "model": self.budget_status(),
            "observation_file": "evidence/observations.jsonl",
            **(
                {
                    "measured_development_groups": len(self.state["measured_groups"]),
                    "recent_stop_investigations": self.state["investigations"][-4:],
                    "recent_revisions": self.state["revisions"][-4:],
                    "intermediate_panel_groups": len(self.intermediate_groups),
                    "two_block_confirmation_bound_before_intermediate": (
                        worker.get("minimum_confirmation_queries", 0)
                        + 2 * len(FILTERS) * len(self.intermediate_groups)
                    ),
                    "fresh_repair_reserve_groups": len(
                        self.repair_groups - set(self.state["measured_groups"])
                    ),
                }
                if self.revision
                else {}
            ),
        }

    def breadth_board(self):
        from .breadth import scoreboard

        return scoreboard(self)

    def screen(self, paths, handles, blocks, *, parent_id=None, original_failures=None):
        policies = [self.workspace.policy(path) for path in paths]
        if self.independent and any(not policy["programs"] for policy in policies):
            raise ValueError("Submit at least one executable condition program for screening.")
        if self.breadth and parent_id is None and blocks is None:
            from .breadth import executable

            # The same program may be tested on a different panel or with timing.
            known = {
                executable(c["policy"])
                for c in self.state["candidates"].values()
                if {
                    r["handle"]
                    for r in c["screen_result"]["quality"]
                    if r["family"] == c["screen_family"]
                }
                == set(handles)
            }
            for policy in policies:
                key = executable(policy)
                if key in known:
                    raise ValueError("Executable already screened on these handles")
                known.add(key)
        payload = {"kind": "screen_quality", "handles": handles}
        if blocks is not None:
            payload.update(kind="screen", blocks=blocks)
        preceding = []
        if parent_id is not None:
            parent = self.state["candidates"][parent_id]["policy"]
            if all(policies[0][key] == parent[key] for key in ("programs", "fuel", "state_slots")):
                raise ValueError("revision must change the executable stopping policy")
            preceding = [parent]
            if original_failures is not None:
                payload.update(kind="revision", original_failures=original_failures)
        result = self.remote({**payload, "policies": preceding + policies})
        ids = []
        for i, (path, policy) in enumerate(zip(paths, policies, strict=True), start=len(preceding)):
            cid = "c" + str(len(self.state["candidates"]) + 1)
            self.state["candidates"][cid] = {
                "policy": policy,
                "hash": digest(policy),
                "structure": structure(policy),
                "screened": True,
                "screen_result": result,
                "screen_family": f"candidate:{i}",
                "policy_path": path,
            }
            ids.append(cid)
        self.state["rounds"].append(
            {"status": "complete", "request_id": result["request_id"], "candidate_ids": ids}
        )
        return {
            "candidate_ids": ids,
            **self.feedback(result),
            "evidence_file": "evidence/observations.jsonl",
        }

    def _call(self, name, args):
        if name == "inspect_state":
            if self.comparison:
                return self.compact_state()
            return {
                "worker": self.client.status(),
                "model": self.budget_status(),
                "observed_conditions": self.state["observed_filters"],
                "unobserved_conditions": sorted(
                    set(self.conditions) - set(self.state["observed_filters"])
                ),
                "plans": self.state["plans"],
                "rounds": self.state["rounds"],
                "candidates": {
                    k: {x: v[x] for x in ("hash", "structure", "screened")}
                    for k, v in self.state["candidates"].items()
                },
            }
        if name == "list_queries":
            queries = read(self.root / "agent/task.json")["queries"]
            if self.revision:
                reserved = self.intermediate_groups | self.repair_groups
                if self.independent:
                    reserved |= self.screen_groups
                queries = [r for r in queries if r["group"] not in reserved]
            offset, limit = args.get("offset", 0), args.get("limit", 64)
            if (
                type(offset) is not int
                or type(limit) is not int
                or offset < 0
                or not 1 <= limit <= 256
            ):
                raise ValueError("invalid static handle page")
            return {"queries": queries[offset : offset + limit], "total": len(queries)}
        if name == "plan_search":
            if not isinstance(args["plan"], str) or len(args["plan"].strip()) < 80:
                raise ValueError(
                    "describe acquisition, distinct hypotheses, validation, cost and budget"
                )
            self.state["plans"].append(args["plan"])
            return {"registered": True}
        if not self.state["plans"]:
            raise ValueError("register an acquisition/search plan first")
        resources = self.client.status()
        if name != "finish" and (
            resources.get("status") != "running" or resources["discovery_seconds_remaining"] <= 60
        ):
            raise ValueError("discovery clock closed; no more research/evidence actions")
        if name == "extend_incumbent":
            from .extension import extend_same_run

            return extend_same_run(self, args["candidate_id"], args["filter"], resources)
        if name in ("acquire", "profile_features"):
            if self.independent and any(
                self.development[h]["group"] in self.screen_groups for h in args["handles"]
            ):
                raise ValueError(
                    "Choose acquisition handles from list_queries; the common screen is reserved."
                )
            if self.comparison and not self.revision:
                from .comparison import panels

                if set(args["handles"]) & set(panels(self.root, self.comparison)[2]):
                    raise ValueError("comparison screen handles are reserved for native screening")
            result = self.remote({"kind": "acquire" if name == "acquire" else "profile", **args})
            if self.comparison:
                return {
                    "records_added": len(result["evidence"]),
                    "status": self.compact_state(),
                    "acquisition_faults": [
                        r for r in result["acquisition_diagnostics"] if r["fault"] or r["exhausted"]
                    ][:8],
                    "profile_timing": (
                        result["timing"]["families"]["capture"]["all"] if result["timing"] else None
                    ),
                }
            return {
                "records_added": len(result["evidence"]),
                "evidence_file": "evidence/observations.jsonl",
                "timing": result["timing"],
                "budgets": result["ledger"],
                "acquisition_diagnostics": result["acquisition_diagnostics"],
            }
        if name == "submit_policy":
            hypothesis = args["hypothesis"].strip()
            if not 1 <= len(hypothesis) <= 3000:
                raise ValueError("Describe the hypothesis in 1 to 3000 characters.")
            policy = validate(json.loads(args["policy_json"]))
            path = f"policies/authored-{uuid.uuid4().hex}.json"
            write(self.root / "agent" / path, policy)
            return self._call("screen_quality", {"policy_paths": [path]})
        if name == "propose_policy":
            from .breadth import propose

            return propose(self, args, resources)
        if name == "investigate_stop":
            return investigate(self, args)
        if name == "evaluate_revision":
            parent_id = args["parent_candidate_id"]
            hypothesis = args["hypothesis"].strip()
            if not 1 <= len(hypothesis) <= 1200:
                raise ValueError("describe what the revised policy changes and why")
            original, handles, investigations = revision_panel(self, parent_id)
            feedback = self.screen(
                [args["policy_path"]],
                handles,
                args.get("blocks"),
                parent_id=parent_id,
                original_failures=original,
            )
            receipt = {
                "parent_candidate_id": parent_id,
                "revised_candidate_id": feedback["candidate_ids"][0],
                "investigation_request_ids": investigations,
                "request_id": self.state["rounds"][-1]["request_id"],
                "screened_groups": len(handles) // len(FILTERS),
                "previously_unmeasured_groups": len(handles) // len(FILTERS),
                "original_failure_cases": len(original),
                "parent_family": "candidate:0",
                "revision_family": "candidate:1",
                "hypothesis": hypothesis,
            }
            rows = self.state["candidates"][receipt["revised_candidate_id"]]["screen_result"]
            receipt["paired_quality_changes"] = revision_outcomes(rows["quality"])
            feedback["stop_changes"] = record_stop_changes(
                self, parent_id, receipt["revised_candidate_id"], paired=True
            )
            receipt["stop_changes_artifact"] = feedback["stop_changes"]["artifact"]
            self.state["revisions"].append(receipt)
            write(self.root / "agent/evidence" / receipt["request_id"] / "revision.json", receipt)
            return {
                **feedback,
                "revision": receipt,
                "quality_by_family": feedback["first_stop_by_panel"]["fresh"],
            }
        if name == "research_python":
            return self.workspace.execute(
                args["code"], resources["discovery_seconds_remaining"] - 60
            )
        if name == "fit_batch":
            from .comparison import check_portfolio

            check_portfolio(args["checkpoints"], args["features"])
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,60}", args["name"]):
                raise ValueError("simple portfolio name required")
            prefix = "policies/" + args["name"] + "-" + uuid.uuid4().hex[:12]
            metadata = "scratch/batch-" + uuid.uuid4().hex + ".json"
            settings = {
                "run_id": self.run_id,
                "max_loss": self.max_loss,
                "checkpoints": args["checkpoints"],
                "features": args["features"],
            }
            source = f"""import json
from pathlib import Path
from fit import fit_batch
with Path("evidence/observations.jsonl").open() as stream:
    records = [json.loads(line) for line in stream]
ranked = fit_batch(records, **{settings!r})
for entry in ranked:
    entry["policy_path"] = {prefix!r} + "-" + entry["name"] + ".json"
    Path(entry["policy_path"]).write_text(json.dumps(entry.pop("policy"), allow_nan=False))
Path({metadata!r}).write_text(json.dumps(ranked, allow_nan=False))
"""
            receipt = self.workspace.execute(source, resources["discovery_seconds_remaining"] - 60)
            if receipt["exit_code"] != 0:
                return {"fit_failed": True, **receipt}
            ranked = read(self.root / "agent" / metadata)
            for entry in ranked:
                self.workspace.policy(entry["policy_path"])
            summaries = [{k: r[k] for k in ("name", "policy_path", "all")} for r in ranked]
            self.state["latest_portfolio"] = summaries
            return {
                "candidates": summaries,
                "full_first_stop_feedback": metadata,
                "native_validation_required": True,
            }
        if name == "fit_policy":
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", args["name"]):
                raise ValueError("simple artifact name required")
            path = "policies/" + args["name"] + ".json"
            metadata = "scratch/fit-" + uuid.uuid4().hex + ".json"
            settings = {
                "run_id": self.run_id,
                "max_loss": self.max_loss,
                **{k: v for k, v in args.items() if k != "name"},
            }
            source = f"""import json
from pathlib import Path
from fit import fit
records = [json.loads(line) for line in Path("evidence/observations.jsonl").open()]
answer = fit(records, **{settings!r})
Path({path!r}).write_text(json.dumps(answer.pop("policy"), allow_nan=False))
Path({metadata!r}).write_text(json.dumps(answer, allow_nan=False))
"""
            receipt = self.workspace.execute(source, resources["discovery_seconds_remaining"] - 60)
            if receipt["exit_code"] != 0:
                return {"fit_failed": True, **receipt}
            self.workspace.policy(path)
            answer = read(self.root / "agent" / metadata)
            return {
                "policy_path": path,
                "validation": answer["validation"],
                "excluded_incompatible_schedule_records": answer.get(
                    "excluded_incompatible_schedule_records", 0
                ),
                "native_validation_required": True,
            }
        if name in ("evaluate", "screen_quality"):
            paths = args["policy_paths"]
            if not 1 <= len(paths) <= 4:
                raise ValueError("one to four candidates per exploratory batch")
            handles = args.get("handles")
            if handles is None and self.comparison:
                from .comparison import panels

                handles = panels(self.root, self.comparison)[2]
            if not handles:
                raise ValueError("explicit screening handles are required")
            blocks = args.get("blocks", 2) if name == "evaluate" else None
            return self.screen(paths, handles, blocks)
        if name in ("confirm", "confirm_intermediate"):
            candidate_id = args["candidate_id"]
            candidate = self.state["candidates"][candidate_id]
            intermediate_binding = {}
            if self.revision and self.intermediate_groups:
                if "intermediate" not in candidate:
                    result = self.remote(
                        {"kind": "intermediate", "policies": [candidate["policy"]], "handles": []}
                    )
                    candidate["intermediate"] = result
                    self.state["rounds"].append(
                        {
                            "status": "complete",
                            "request_id": result["request_id"],
                            "intermediate": candidate_id,
                        }
                    )
                intermediate = candidate["intermediate"]
                passed = quality_ok(intermediate, "candidate:0", self.max_loss)
                if name == "confirm_intermediate" or not passed:
                    return {
                        **self.feedback(intermediate),
                        "candidate_id": candidate_id,
                        "stage": "intermediate",
                        "intermediate_quality_pass": passed,
                        "fresh_repair_reserve_groups": len(
                            self.repair_groups - set(self.state["measured_groups"])
                        ),
                    }
                intermediate_binding = {"intermediate_request_id": intermediate["request_id"]}
            result = self.remote(
                {
                    "kind": "confirm",
                    "policies": [candidate["policy"]],
                    "handles": [],
                    "blocks": args.get("blocks", 2),
                    **intermediate_binding,
                }
            )
            previous = candidate.get("confirmation")
            previous_rank = confirmation_rank(previous, self.max_loss) if self.target_free else None
            if (
                previous_rank is None
                or previous_rank[0] >= 1
                or (confirmation_rank(result, self.max_loss) < previous_rank)
            ):
                candidate["confirmation"] = result
            self.state["rounds"].append(
                {
                    "status": "complete",
                    "request_id": result["request_id"],
                    "confirmation": args["candidate_id"],
                }
            )
            if not result["full_quality"] and self.revision:
                return {
                    **self.feedback(result),
                    "stage": "confirmation_stopped_for_repairs",
                    "candidate_id": candidate_id,
                    "fresh_repair_reserve_groups": len(
                        self.repair_groups - set(self.state["measured_groups"])
                    ),
                }
            return {
                **self.feedback(result),
                **(
                    {"best_qualified_policy": self.qualified_incumbent()}
                    if self.target_free
                    else {}
                ),
            }
        if name == "finish":
            status = {**self.client.status(), **self.budget_status()}
            disposition = stopping_review(
                self.state,
                self.limits,
                args["candidate_id"],
                args["report"],
                status,
                self.max_loss,
                freeze_latency_target=self.freeze_latency_target,
                preserve_unqualified_nomination=self.per_filter_timing_margin is not None
                and not self.target_free,
                target_free=self.target_free,
                conditions=self.conditions,
            )
            if (
                self.breadth
                and args["candidate_id"] is None
                and not disposition["resource_exit"]
                and self.state.get("opening")
                and len(self.state["revisions"]) >= 2
            ):
                opening = {r["id"] for r in self.state["opening"]["screened"]}
                children = {r["revised_candidate_id"] for r in self.state["revisions"]}
                from .breadth import executable

                tested = {
                    executable(c["policy"])
                    for k, c in self.state["candidates"].items()
                    if k not in opening | children
                }
                if len(tested) < 2 and float(status.get("model_remaining_usd", 0)) > 1:
                    raise ValueError(
                        "Test two further independently chosen policies with "
                        "propose_policy or screen_quality before voluntary abstention."
                    )
            if self.revision and not self.independent:
                fresh_groups = (
                    {r["group"] for r in self.development.values()}
                    - set(self.state["measured_groups"])
                    - self.intermediate_groups
                )
                review_abstention(self.state, disposition, len(fresh_groups), self.max_loss)
            self.freeze(disposition)
            return disposition
        raise ValueError("unknown tool")

    def qualified_incumbent(self):
        candidate_id = best_qualified(self.state, self.max_loss)
        if candidate_id is None:
            return None
        candidate = self.state["candidates"][candidate_id]
        confirmation = candidate["confirmation"]
        return {
            "candidate_id": candidate_id,
            "policy_path": candidate.get("policy_path"),
            "development_confirmation_request_id": confirmation["request_id"],
            "timing_vs_native": native_timing(confirmation["timing"], "candidate:0"),
        }

    def freeze(self, disposition):
        candidate_id = disposition["candidate_id"]
        policy = (
            self.state["candidates"][candidate_id]["policy"] if candidate_id else empty_policy()
        )
        write(
            self.root / "host/freeze.json",
            {
                "run_id": self.run_id,
                "policy": policy,
                "disposition": disposition,
                "test_feedback_seen": False,
            },
        )
        self.state["terminal"] = disposition

    def freeze_at_budget_limit(self, reason):
        if not self.target_free or not coverage_complete(self.state, self.limits, self.conditions):
            return
        incumbent = self.qualified_incumbent()
        if incumbent:
            candidate_id = incumbent["candidate_id"]
            self.freeze(
                {
                    "status": "policy_frozen",
                    "search_coverage_requirement_met": True,
                    "resource_exit": True,
                    "reason": reason,
                    "selected_by": "controller_budget_fallback",
                    "candidate_id": candidate_id,
                    "policy_sha256": self.state["candidates"][candidate_id]["hash"],
                    "development_confirmation_request_id": incumbent[
                        "development_confirmation_request_id"
                    ],
                }
            )
            write(self.path, self.state)


def empty_policy():
    return {
        "schema": "fannagent.broad-stop.v3",
        "name": "native-outcome",
        "rationale": "No qualified winner; native continuation",
        "fuel": 16000000,
        "state_slots": 0,
        "programs": {},
    }
