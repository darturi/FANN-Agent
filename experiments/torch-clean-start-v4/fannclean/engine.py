"""Trusted acquisition/evaluation engine. Never imports empirical data from another run."""

import math
from pathlib import Path

from fannagent.api.broad_policy import (
    DECIDE,
    FEATURES,
    condition_name,
    feature_mask,
    sum_masks,
    validate,
)

from .core import (
    FILTERS,
    Ledger,
    Limits,
    canonical,
    digest,
    final_inputs,
    frozen,
    read,
    read_published,
    write,
)
from .feedback import intact, preserves_quality


def empty():
    return {
        "schema": "fannagent.broad-stop.v3",
        "name": "native",
        "rationale": "No stopping program",
        "fuel": 16000000,
        "state_slots": 0,
        "programs": {},
    }


def capture_policy(points, features, conditions=FILTERS):
    root = ["available", ["feature", features[0]]]
    for feature in features[1:]:
        # The capture arm always continues, so its decision is irrelevant.
        # AND preserves other requested dependencies when available(checkpoint)
        # specializes to True. OR would fold the whole collector to a constant.
        root = ["and", root, ["available", ["feature", feature]]]
    return {
        **empty(),
        "name": "requested-observations",
        "programs": {
            condition_name(t): {
                "checkpoints": points,
                "root": root,
                "updates": {},
            }
            for t in conditions
        },
    }


def bindings(payload, conditions=FILTERS):
    only_quality = (
        payload["kind"] in ("screen_quality", "intermediate", "revision")
        and "blocks" not in payload
    )
    result = {} if only_quality else {"empty": (empty(), False)}
    if payload["kind"] in ("acquire", "profile"):
        result["capture"] = (
            capture_policy(payload["checkpoints"], payload["features"], conditions), True
        )
    else:
        allowed = {condition_name(t) for t in conditions}
        for i, policy in enumerate(payload["policies"]):
            validate(policy)
            if not set(policy["programs"]) <= allowed:
                raise ValueError("policy names a condition outside the sealed workload")
            result[f"candidate:{i}"] = (policy, False)
            if not only_quality:
                result[f"matched:{i}"] = (policy, True)
    return result


def score(output, truth):
    ids = [r[0] for r in output]
    if len(ids) > 10 or len(set(ids)) != len(ids) or any(not math.isfinite(r[1]) for r in output):
        raise ValueError("invalid raw ANN output")
    return sum(i in {r[0] for r in truth} for i in ids) / min(10, len(truth)) if truth else 1.0


class Engine:
    def __init__(self, root, factory, *, preview=False):
        self.root, self.factory = Path(root), factory
        config = read(self.root / "config.json")
        self.run_id, self.limits = config["run_id"], Limits(**config["limits"])
        self.conditions = config.get("conditions", FILTERS)
        self.max_loss = config.get("max_relative_mean_recall_loss")
        self.cases = {r["handle"]: r for r in read(self.root / "private/cases.json")}
        self.intermediate_groups, self.repair_groups = set(), set()
        comparison = config.get("comparison", {})
        self.development_only = comparison.get("development_only", False)
        self.timing_design = comparison.get("timing_design")
        self.optimizable_latency_share = comparison.get("optimizable_latency_share", 1)
        self.confirmation_panel_seed = (
            comparison["seed"] if comparison.get("mode") == "agent_from_scratch" else None
        )
        self.per_filter_timing_margin = comparison.get("per_filter_timing_margin")
        self.final_blocks = comparison.get("final_blocks", 2)
        if "repair_groups" in comparison:
            from .comparison import panel_groups

            _, groups = panel_groups(
                (r for r in self.cases.values() if r["role"] == "development"), comparison
            )
            self.intermediate_groups = set(groups["intermediate"])
            self.repair_groups = set(groups["repair"])
        self.breadth = comparison.get("breadth_first", False)
        self.ledger = (
            None
            if preview
            else Ledger(
                self.root / "private/query-ledger.json",
                self.limits,
                self.run_id,
                checkpoint_every=64,
            )
        )

    def selection(self, payload):
        if payload["kind"] == "intermediate":
            if not self.intermediate_groups or payload["handles"] != []:
                raise ValueError("intermediate confirmation uses its sealed development panel")
            return [r for r in self.cases.values() if r["group"] in self.intermediate_groups]
        if payload["kind"] in ("confirm", "final"):
            if payload["kind"] == "final" and read(self.root / "config.json").get("comparison"):
                return [r for r in self.cases.values() if r["role"] == "test"]
            return [
                r
                for r in self.cases.values()
                if payload["kind"] == "final" or r["role"] == "development"
            ]
        handles = payload["handles"]
        if (
            not isinstance(handles, list)
            or not 1 <= len(handles) <= 512
            or len(set(handles)) != len(handles)
        ):
            raise ValueError("one to 512 distinct development handles required")
        if payload["kind"] == "revision":
            original = payload["original_failures"]
            if (
                not isinstance(original, list)
                or not original
                or len(set(original)) != len(original)
            ):
                raise ValueError("revision requires distinct original failure handles")
            fresh_cases = [self.cases[h] for h in handles]
            fresh_groups = {c["group"] for c in fresh_cases}
            if fresh_groups & self.intermediate_groups:
                raise ValueError("the intermediate panel is reserved for confirmation")
            if any(self.cases[h]["group"] in fresh_groups for h in original):
                raise ValueError("original failures and fresh groups must be disjoint")
            if len(handles) != len(fresh_groups) * len(self.conditions) or any(
                (self.root / "private/cache" / (digest(h) + ".json")).exists() for h in handles
            ):
                raise ValueError("revision requires complete, previously unmeasured vector groups")
            handles = original + handles
        selected = [self.cases[h] for h in handles]
        if any(r["role"] != "development" for r in selected):
            raise ValueError("protected queries cannot be acquired during discovery")
        protected = self.intermediate_groups | self.repair_groups
        ordinary = selected if payload["kind"] != "revision" else [self.cases[h] for h in original]
        if any(r["group"] in protected and not self.cached(r) for r in ordinary):
            raise ValueError(
                "unmeasured intermediate and repair vectors are reserved. "
                "Choose ordinary development handles."
            )
        return selected

    def cached(self, case):
        return (self.root / "private/cache" / (digest(case["handle"]) + ".json")).is_file()

    def validate_request(self, payload):
        cases, worst = self.request_bound(payload)
        if self.breadth and payload["kind"] not in ("revision", "final"):
            ledger = read(self.ledger.path)
            completed = sum(
                r.get("kind") == "revision" and r["status"] == "settled"
                for r in ledger["requests"].values()
            )
            discovery = self.limits.query_cap - self.limits.final_reserve
            reserve = max(0, 2 - completed) * (discovery // 20)
            if ledger["charged"] + worst > discovery - reserve:
                raise ValueError("This request would spend the reserved paired-repair queries")
        return cases, worst

    def request_bound(self, payload):
        kind = payload.get("kind")
        if self.development_only and kind not in ("acquire", "screen_quality", "screen"):
            raise ValueError("development-only experiment admits acquisition and screening only")
        if kind not in (
            "acquire",
            "profile",
            "screen_quality",
            "intermediate",
            "revision",
            "screen",
            "confirm",
            "final",
        ):
            raise ValueError("unknown action")
        expected = {"kind", "handles", "policies"}
        if kind in ("acquire", "profile"):
            expected = {"kind", "handles", "checkpoints", "features"}
        elif kind == "revision":
            expected.add("original_failures")
            if "blocks" in payload:
                expected.add("blocks")
        elif kind not in ("screen_quality", "intermediate"):
            expected.add("blocks")
        if kind == "confirm" and self.intermediate_groups:
            expected.add("intermediate_request_id")
        if set(payload) != expected:
            raise ValueError("unexpected request fields")
        cases = self.selection(payload)
        missing = sum(not self.cached(c) for c in cases)
        conditions = {r["filter"] for r in cases}
        if kind in ("profile", "screen"):
            groups = {r["group"] for r in cases}
            conditions = {r["filter"] for r in cases}
            if len(groups) < 2 or len(cases) != len(groups) * len(conditions):
                raise ValueError(
                    "timing requires at least two groups with balanced requested conditions"
                )
        if kind in ("acquire", "profile"):
            cps, features = payload["checkpoints"], payload["features"]
            if (
                not isinstance(cps, list)
                or not 1 <= len(cps) <= 4096
                or cps != sorted(set(cps))
                or any(type(c) is not int or not 1 <= c <= 4096 for c in cps)
            ):
                raise ValueError("a sorted unique legal checkpoint schedule is required")
            if (
                not isinstance(features, list)
                or not features
                or len(set(features)) != len(features)
                or not set(features) <= set(FEATURES)
            ):
                raise ValueError("only declared causal features may be requested")
            return cases, 2 * missing + len(cases) * (1 + len(cps)) + (
                14 * len(cases) + 8 * len(conditions) if kind == "profile" else 0
            )
        policies = payload["policies"]
        if (
            not isinstance(policies, list)
            or not 1 <= len(policies) <= 4
            or kind in ("intermediate", "confirm", "final")
            and len(policies) != 1
        ):
            raise ValueError("one to four exploratory policies; one confirmation/final policy")
        if kind == "revision" and len(policies) != 2:
            raise ValueError("revision compares one parent and one child")
        for policy in policies:
            validate(policy)
        if kind == "confirm" and self.intermediate_groups:
            from .search import quality_ok

            receipt = payload["intermediate_request_id"]
            if (
                not isinstance(receipt, str)
                or len(receipt) != 32
                or any(c not in "0123456789abcdef" for c in receipt)
            ):
                raise ValueError("invalid intermediate request identity")
            passed = read_published(self.root / "private/requests" / receipt / "response.json")
            intermediate = {"kind": "intermediate", "handles": [], "policies": policies}
            if (
                passed["run_id"] != self.run_id
                or passed["request_id"] != receipt
                or passed["payload_sha256"] != digest(intermediate)
                or passed["status"] != "complete"
                or not quality_ok(passed, "candidate:0", self.max_loss)
            ):
                raise ValueError(
                    "full confirmation requires a passing intermediate panel for this exact policy"
                )
        # Candidate audit plus at most one forced prefix per case and policy.
        quality_bound = 2 * missing + len(cases) * 2 * len(policies)
        if "blocks" not in payload:
            return cases, quality_bound
        blocks = payload["blocks"]
        if type(blocks) is not int or not 2 <= blocks <= 6:
            raise ValueError("predeclare two to six blocks")
        if kind == "final" and blocks != self.final_blocks:
            raise ValueError("final block count must match the sealed schedule")
        if kind == "final":
            return cases, read(self.root / "config.json")["final_worst"]
        timed = len(cases)
        if kind == "confirm":
            timed = min(timed, 96 * 7)
        elif kind == "revision":
            timed = len(payload["handles"])
            if timed < 2 * len(self.conditions):
                raise ValueError("timed transfer requires at least two fresh vector groups")
        return cases, quality_bound + blocks * timed * (5 + 4 * len(policies)) + blocks * len(
            conditions
        ) * (3 + 2 * len(policies))

    def process(self, identity, payload, final_manifest=None):
        from .timing import measure, summarize

        cases, worst = self.validate_request(payload)
        final = payload["kind"] == "final"
        if not final and frozen(self.root):
            raise ValueError("final policy frozen; discovery closed")
        if final:
            final_manifest = final_inputs(self.root, payload["policies"][0], final_manifest)
            if (self.root / "private/final-started.json").exists():
                raise ValueError("final evaluation has already been attempted; no reruns")
            write(
                self.root / "private/final-started.json",
                {"request_id": identity, "run_id": self.run_id},
            )
        request_dir = self.root / "private/requests" / identity
        request_dir.mkdir(parents=True, exist_ok=False)
        write(request_dir / "request.json", {"run_id": self.run_id, "payload": payload})
        self.ledger.reserve(identity, worst, final, kind=payload["kind"])
        evidence, raw_quality, acquisition_diagnostics = [], [], []
        fresh_reserve = set()
        if payload["kind"] == "confirm" and self.repair_groups:
            used = {
                c["group"] for c in cases if c["group"] in self.repair_groups and self.cached(c)
            }
            fresh_reserve = self.repair_groups - used
            cases.sort(key=lambda c: (c["group"] in fresh_reserve, c["group"]))
        program_bindings = bindings(payload, self.conditions)
        oracles = []
        if final:
            refs = final_manifest["comparison"]
            for name in ("oracle_full", "oracle_test"):
                if name in refs:
                    validate(refs[name])
                    program_bindings[name] = (refs[name], False)
                    oracles.append(name)

        def oracle_families(case):
            return [f for f in oracles if f != "oracle_test" or case["role"] == "test"]

        prefix_panels = {}
        if final:
            for family in ("candidate:0", *oracles):
                eligible = [c for c in cases if family != "oracle_test" or c["role"] == "test"]
                prefix_panels[family] = sorted(
                    {c["group"] for c in eligible},
                    key=lambda g: digest([self.run_id, "independent-prefix-panel", family, g]),
                )[:16]
            write(request_dir / "independent-prefix-panels.json", prefix_panels)
        with (
            self.ledger.checkpoint_on_exit(),
            self.factory(program_bindings, request_dir) as backend,
            (request_dir / "queries.jsonl").open("ab", buffering=262144) as journal,
        ):
            reference_memory = {}

            def query(case, family, reader=0, audit=False, checkpoint=None):
                ordinal = self.ledger.tick(identity, "exact" if family == "exact" else "ann")
                result = backend.execute(
                    case, family, reader=reader, audit=audit, checkpoint=checkpoint
                )
                if result["request_ns"] <= 0:
                    raise ValueError("invalid native timer")
                result["query_ordinal"] = ordinal
                # Preserve completed measurements even when a later query/cleanup fails.
                journal.write(
                    canonical(
                        {
                            "handle": case["handle"],
                            "family": family,
                            "reader": reader,
                            "forced_checkpoint": checkpoint,
                            "result": result,
                        }
                    )
                    + b"\n"
                )
                if ordinal % 64 == 0:
                    journal.flush()
                    __import__("os").fsync(journal.fileno())
                return result

            def baseline(case):
                if case["handle"] in reference_memory:
                    return reference_memory[case["handle"]]
                path = self.root / "private/cache" / (digest(case["handle"]) + ".json")
                if path.exists():
                    cached = read(path)
                    if cached["run_id"] != self.run_id:
                        raise ValueError("cross-run reference cache rejected")
                    producer = read(self.ledger.path)["requests"].get(cached.get("request_id"), {})
                    if (
                        cached.get("case_sha256") != digest(case)
                        or not producer
                        or not 0
                        < cached.get("native_ordinal", 0)
                        < cached.get("truth_ordinal", 0)
                        <= producer["actual"]
                    ):
                        raise ValueError("reference cache lacks same-run executed-query provenance")
                    reference_memory[case["handle"]] = cached
                    return cached
                native, truth = query(case, "native", audit=True), query(case, "exact")
                cached = {
                    "run_id": self.run_id,
                    "native": native["output"],
                    "truth": truth["output"],
                    "native_recall": score(native["output"], truth["output"]),
                    "request_id": identity,
                    "case_sha256": digest(case),
                    "native_ordinal": native["query_ordinal"],
                    "truth_ordinal": truth["query_ordinal"],
                    "native_request_ns": native["request_ns"],
                    "native_layer0_work": native.get("layer0_work"),
                }
                write(path, cached)
                reference_memory[case["handle"]] = cached
                return cached

            def public(case, result, frame, ref, kind, label=None):
                values = frame.get("values", [])
                if len(values) != len(FEATURES):
                    raise ValueError("causal observation has the wrong schema")
                record = {
                    "run_id": self.run_id,
                    "request_id": identity,
                    "query_ordinal": result["query_ordinal"],
                    "handle": case["handle"],
                    "group": case["group"],
                    "filter": case["filter"],
                    "kind": kind,
                    "checkpoint": frame["checkpoint"],
                    "features": dict(zip(FEATURES, values, strict=True)),
                    "label": label,
                    "native_recall": ref["native_recall"],
                    "native_request_ns": ref["native_request_ns"],
                    "collector_request_ns": result["request_ns"],
                    "diagnostic_single_query_timing_only": True,
                    "native_count": len(ref["native"]),
                    "native_layer0_work": ref.get("native_layer0_work"),
                    "observation_schedule": result.get(
                        "observation_schedule", payload.get("checkpoints")
                    ),
                    "fault": result.get("fault", False),
                    "exhausted": result.get("exhausted", False),
                    "policy_hash": result.get("policy_hash"),
                }
                if kind == "acquisition":
                    record["collected_features"] = sorted(
                        {"checkpoint", "layer0_distance_evaluations", *payload["features"]}
                    )
                    if not record["fault"] and not record["exhausted"]:
                        record["last_reached_checkpoint"] = result["frames"][-1]["checkpoint"]
                return record

            if payload["kind"] in ("acquire", "profile"):
                requested_mask = DECIDE | sum_masks(
                    feature_mask(["feature", name]) for name in payload["features"]
                )
                for case in cases:
                    ref = baseline(case)
                    captured = query(case, "capture", audit=True)
                    if captured["output"] != ref["native"]:
                        raise ValueError("observation changed native output")
                    if (
                        ref.get("native_layer0_work") is not None
                        and captured.get("layer0_work") != ref["native_layer0_work"]
                    ):
                        raise ValueError("forced continuation changed terminal search work")
                    acquisition_diagnostics.append(
                        {
                            "handle": case["handle"],
                            "fault": captured.get("fault", False),
                            "exhausted": captured.get("exhausted", False),
                            "reached_frames": len(captured["frames"]),
                            "requested_checkpoints": len(payload["checkpoints"]),
                        }
                    )
                    for frame in captured["frames"]:
                        # The native adapter always returns the audit mask. Some synthetic
                        # adapters used for testing omit it.
                        if frame.get("mask", requested_mask) & requested_mask != requested_mask:
                            raise ValueError("capture omitted a requested collector dependency")
                        if frame.get("fault") or frame.get("exhausted"):
                            continue
                        stopped = query(case, "forced", checkpoint=frame["checkpoint"])
                        if stopped["checkpoint"] != frame["checkpoint"]:
                            raise ValueError("forced prefix did not reach its requested checkpoint")
                        label = {
                            "recall": score(stopped["output"], ref["truth"]),
                            "result_count": len(stopped["output"]),
                            "query_ordinal": stopped["query_ordinal"],
                            "request_ns": stopped["request_ns"],
                        }
                        label["safe"] = label["recall"] + 1e-12 >= ref["native_recall"]
                        label["count_preserving"] = label["result_count"] >= len(ref["native"])
                        evidence.append(public(case, captured, frame, ref, "acquisition", label))

                def families(_):
                    return ["capture", "clone", "empty"]
            else:
                expected = {}
                original_failures = set(payload.get("original_failures", []))
                failed_confirmation = False
                previous_group = None
                for case in cases:
                    if (
                        failed_confirmation
                        and case["group"] in fresh_reserve
                        and case["group"] != previous_group
                    ):
                        # Finish the failing group but keep every remaining fresh group for repairs.
                        break
                    previous_group = case["group"]
                    ref = baseline(case)
                    families_for_case = [f"candidate:{i}" for i in range(len(payload["policies"]))]
                    families_for_case += oracle_families(case)
                    for family in families_for_case:
                        actual = query(case, family, audit=True)
                        cp = actual["checkpoint"]
                        forced_audit = bool(
                            cp and (not final or case["group"] in prefix_panels[family])
                        )
                        wanted = ref["native"] if not cp else actual["output"]
                        if forced_audit:
                            wanted = query(case, "forced", checkpoint=cp)["output"]
                        if actual["output"] != wanted:
                            raise ValueError("compiled decision/output audit failed")
                        record = {
                            "run_id": self.run_id,
                            "request_id": identity,
                            "query_ordinal": actual["query_ordinal"],
                            "fault": actual.get("fault", False),
                            "exhausted": actual.get("exhausted", False),
                            "handle": case["handle"],
                            "group": case["group"],
                            "role": case["role"],
                            "filter": case["filter"],
                            "family": family,
                            "checkpoint": cp,
                            "independent_forced_prefix_audit": forced_audit,
                            "recall": score(actual["output"], ref["truth"]),
                            "native_recall": ref["native_recall"],
                            "count": len(actual["output"]),
                            "native_count": len(ref["native"]),
                            "native_layer0_work": ref.get("native_layer0_work"),
                            "policy_layer0_work": actual.get("layer0_work"),
                        }
                        if not final:
                            record["native_reference_ns"] = ref["native_request_ns"]
                        if payload["kind"] == "revision":
                            record["panel"] = (
                                "original_failures"
                                if case["handle"] in original_failures
                                else "fresh"
                            )
                        raw_quality.append(record)
                        # A recall-only loss can be offset by the remaining cases.
                        if fresh_reserve and (
                            not intact(record)
                            or (self.max_loss is None and not preserves_quality(record))
                        ):
                            failed_confirmation = True
                        expected[case["handle"], family] = actual["output"]
                        if (
                            payload["kind"] in ("screen_quality", "intermediate", "revision")
                            and not cp
                            and not record["fault"]
                            and not record["exhausted"]
                        ):
                            # Native continuation already establishes final quality. A cheap
                            # screen buys no extra forced label for an earlier, unused frame.
                            continue
                        if not final:
                            artifact = payload["policies"][int(family.split(":")[1])]
                            predicate = condition_name(case["filter"])
                            actual["observation_schedule"] = (
                                artifact["programs"].get(predicate, {}).get("checkpoints", [])
                            )
                        if (
                            not final
                            and actual["frames"]
                            and not record["fault"]
                            and not record["exhausted"]
                        ):
                            frame = actual["frames"][-1]
                            # Continuing to native does NOT label an earlier observed prefix safe.
                            prefix = (
                                actual
                                if cp
                                else query(case, "forced", checkpoint=frame["checkpoint"])
                            )
                            prefix_recall = score(prefix["output"], ref["truth"])
                            label = {
                                "query_ordinal": prefix["query_ordinal"],
                                "recall": prefix_recall,
                                "result_count": len(prefix["output"]),
                                "safe": prefix_recall + 1e-12 >= record["native_recall"],
                                "count_preserving": len(prefix["output"]) >= record["native_count"],
                            }
                            actual["policy_hash"] = digest(
                                payload["policies"][int(family.split(":")[1])]
                            )
                            evidence.append(
                                public(case, actual, actual["frames"][-1], ref, "evaluation", label)
                            )
                        elif not final and actual["frames"]:
                            evidence.append(
                                public(
                                    case,
                                    actual,
                                    actual["frames"][-1],
                                    ref,
                                    "resource_failure",
                                    None,
                                )
                            )

                def families(c):
                    return (
                        [
                            f
                            for i in range(len(payload["policies"]))
                            for f in (f"candidate:{i}", f"matched:{i}")
                        ]
                        + ["clone", "empty"]
                        + oracle_families(c)
                    )

            def timed(case, family, reader):
                result = query(case, family, reader)
                wanted = (
                    expected.get((case["handle"], family))
                    if family.startswith("candidate:") or family.startswith("oracle_")
                    else baseline(case)["native"]
                )
                if payload["kind"] == "profile":
                    wanted = baseline(case)["native"]
                if result["output"] != wanted:
                    raise ValueError("timed output changed; preserve all records and fail")
                return result

            timing = []
            partial_confirmation = payload["kind"] == "confirm" and len(raw_quality) != len(cases)
            if not partial_confirmation and (payload["kind"] == "profile" or "blocks" in payload):
                screen = cases
                if payload["kind"] == "revision":
                    screen = [c for c in cases if c["handle"] not in original_failures]
                if payload["kind"] == "confirm":
                    panel = (
                        [self.run_id, identity]
                        if self.confirmation_panel_seed is None
                        else ["confirmation", self.confirmation_panel_seed]
                    )
                    gs = sorted(
                        {r["group"] for r in cases},
                        key=lambda g: digest([*panel, g]),
                    )[:96]
                    screen = [r for r in cases if r["group"] in gs]
                timing = measure(
                    screen,
                    families,
                    timed,
                    int(identity[:8], 16),
                    payload.get("blocks", 2),
                    design=self.timing_design,
                )
            write(request_dir / "quality.json", raw_quality)
            write(request_dir / "timing.json", timing)
            journal.flush()
            __import__("os").fsync(journal.fileno())
        self.ledger.settle(identity, backend.cleanup_verified)
        result = {
            "run_id": self.run_id,
            "request_id": identity,
            "max_relative_mean_recall_loss": self.max_loss,
            "payload_sha256": digest(payload),
            "status": "complete",
            "evidence": [] if final else evidence,
            "quality": [] if final else raw_quality,
            "samples": [] if final else timing,
            "acquisition_diagnostics": acquisition_diagnostics,
            "timing": None
            if final or not timing
            else summarize(
                timing,
                self.limits.bootstrap_draws,
                self.limits.control_tolerance,
                int(identity[:8], 16),
                per_filter_margin=self.per_filter_timing_margin,
                optimizable_latency_share=self.optimizable_latency_share,
            ),
            "full_quality": payload["kind"] == "confirm" and not partial_confirmation,
            "private_cleanup_verified": True,
            "ledger": read(self.ledger.path),
        }
        # Final outcomes and references stay private and cannot re-enter a model conversation.
        if final:
            result = {
                k: v
                for k, v in result.items()
                if k not in ("evidence", "quality", "timing", "samples")
            }
            result["final_complete"] = True
        write(request_dir / "response.json", result)
        if final and read(self.root / "config.json").get("comparison"):
            from .report import analyze

            # NumPy is available in the pinned native runtime, including on workers
            # whose login interpreter cannot analyze timings.
            analyze(self.root, final_manifest)
        return result
